from __future__ import annotations

import asyncio
import sys
import os
import uuid
import logging
from pathlib import Path
from contextlib import asynccontextmanager

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

from fastapi import FastAPI, UploadFile, File, Form, WebSocket, WebSocketDisconnect
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse, FileResponse, JSONResponse

from config import BASE_DIR, UPLOADS_DIR, DOWNLOADS_DIR, DEFAULT_CATEGORIES, DATA_DIR, SUBCATEGORIES_FILE
from browser.manager import browser_manager
from browser import (
    run_scripted_steps, advance_single_conversation,
    download_and_advance_loop, scrape_all_subcategories, ImageUploadFailed,
)
from models.schemas import InputData, TaskStatus
from services.template import render_prompt, get_template, DEFAULT_TEMPLATE
from services import store

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(message)s")
logger = logging.getLogger(__name__)

UPLOADS_DIR.mkdir(exist_ok=True)
DOWNLOADS_DIR.mkdir(exist_ok=True)
DATA_DIR.mkdir(exist_ok=True)

tasks: dict[str, TaskStatus] = {}
ws_connections: dict[str, list[WebSocket]] = {}

# Tasks run one at a time (they share a single browser page). New submissions
# are appended to a FIFO queue and executed in order by a single background worker.
task_queue: list[str] = []          # task_ids waiting to run, in order
task_inputs: dict[str, InputData] = {}  # task_id -> its InputData
task_started: dict[str, object] = {}    # task_id -> datetime started
task_submit_end: dict[str, object] = {} # task_id -> datetime submission phase ended
active_task_id: str | None = None
_queue_worker_running = False
_queue_event: asyncio.Event | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Verify event loop supports subprocess (required by Playwright)
    loop = asyncio.get_running_loop()
    logger.info("Event loop type: %s", type(loop).__name__)
    # One-time cleanup of cross-task duplicate download results (legacy data).
    try:
        removed = store.dedupe_results()
        if removed:
            logger.info("Deduped %d cross-task duplicate result entries", removed)
    except Exception as e:
        logger.warning("dedupe_results failed: %s", e)
    yield
    await browser_manager.close()


app = FastAPI(lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")


@app.get("/", response_class=HTMLResponse)
async def index():
    return (BASE_DIR / "static" / "index.html").read_text(encoding="utf-8")


# --- Run API ---

@app.post("/api/upload")
async def upload_files(files: list[UploadFile] = File(...)):
    paths = []
    for f in files:
        save_path = UPLOADS_DIR / f.filename
        save_path.write_bytes(await f.read())
        paths.append(str(save_path))
    return {"paths": paths}


@app.get("/api/categories")
async def get_categories():
    return {"categories": DEFAULT_CATEGORIES}


@app.get("/api/subcategories")
async def get_subcategories():
    """Return cached subcategories data."""
    import json
    if SUBCATEGORIES_FILE.exists():
        return json.loads(SUBCATEGORIES_FILE.read_text(encoding="utf-8"))
    return {}


@app.post("/api/scrape-subcategories")
async def scrape_subcategories_api():
    """Scrape sub-categories from TikTok trend modal for all industries."""
    import json
    try:
        page = await browser_manager.open_tiktok()
        result = await scrape_all_subcategories(page, DEFAULT_CATEGORIES)
        SUBCATEGORIES_FILE.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        return result
    except Exception as e:
        import traceback
        tb = traceback.format_exc()
        logger.exception("Scrape subcategories failed")
        return JSONResponse({"error": f"{type(e).__name__}: {e}", "traceback": tb}, status_code=500)


@app.post("/api/preview-prompt")
async def preview_prompt(
    product_name: str = Form(""),
    product_price: str = Form(""),
    product_details: str = Form(""),
    selling_points: str = Form(""),
    product_link: str = Form(""),
    country: str = Form(""),
    language: str = Form(""),
    subtitle_enabled: bool = Form(True),
):
    data = InputData(
        product_name=product_name,
        product_price=product_price,
        product_details=product_details,
        selling_points=selling_points,
        product_link=product_link,
        country=country,
        language=language,
        subtitle_enabled=subtitle_enabled,
    )
    return {"prompt": render_prompt(data)}


@app.post("/api/run")
async def run_workflow(
    product_name: str = Form(""),
    product_price: str = Form(""),
    product_details: str = Form(""),
    selling_points: str = Form(""),
    product_link: str = Form(""),
    country: str = Form(""),
    language: str = Form(""),
    subtitle_enabled: bool = Form(True),
    category: str = Form(""),
    sub_category: str = Form(""),
    video_count: int = Form(1),
    start_trend_index: int = Form(0),
    image_paths: str = Form(""),
    video_paths: str = Form(""),
    custom_prompt: str = Form(""),
):
    input_data = InputData(
        product_name=product_name,
        product_price=product_price,
        product_details=product_details,
        selling_points=selling_points,
        product_link=product_link,
        country=country,
        language=language,
        subtitle_enabled=subtitle_enabled,
        category=category,
        sub_category=sub_category,
        video_count=max(1, min(video_count, 20)),
        start_trend_index=max(0, start_trend_index),
        image_paths=[p.strip() for p in image_paths.split(",") if p.strip()],
        video_paths=[p.strip() for p in video_paths.split(",") if p.strip()],
        custom_prompt=custom_prompt,
    )
    task_id = _enqueue_task(input_data)
    return {"task_id": task_id, "status": "queued", "position": _queue_position(task_id)}


@app.post("/api/run/batch")
async def run_batch(history_ids: str = Form("")):
    """Enqueue multiple history/favorite items by their ids (comma-separated)."""
    ids = [i.strip() for i in history_ids.split(",") if i.strip()]
    enqueued = []
    for hid in ids:
        item = store.get_history_item(hid)
        if not item:
            continue
        input_data = InputData(
            product_name=item.get("product_name", ""),
            product_price=item.get("product_price", ""),
            product_details=item.get("product_details", ""),
            selling_points=item.get("selling_points", ""),
            product_link=item.get("product_link", ""),
            country=item.get("country", ""),
            language=item.get("language", ""),
            subtitle_enabled=item.get("subtitle_enabled", True),
            category=item.get("category", ""),
            sub_category=item.get("sub_category", ""),
            video_count=max(1, min(int(item.get("video_count", 1) or 1), 20)),
            start_trend_index=max(0, int(item.get("start_trend_index", 0) or 0)),
            image_paths=item.get("image_paths", []),
            video_paths=item.get("video_paths", []),
            custom_prompt=item.get("custom_prompt", "") or item.get("prompt", ""),
        )
        tid = _enqueue_task(input_data)
        enqueued.append(tid)
    return {"task_ids": enqueued, "count": len(enqueued)}


def _enqueue_task(input_data: InputData) -> str:
    """Create a queued task, append to the FIFO queue, ensure the worker runs."""
    task_id = uuid.uuid4().hex[:8]
    from datetime import datetime
    name = input_data.product_name or f"任务_{datetime.now().strftime('%H%M%S')}"
    tasks[task_id] = TaskStatus(
        task_id=task_id,
        status="queued",
        name=name,
        total_videos=input_data.video_count,
        message="排队中...",
    )
    task_inputs[task_id] = input_data
    task_queue.append(task_id)
    _ensure_queue_worker()
    return task_id


def _queue_position(task_id: str) -> int:
    return task_queue.index(task_id) + 1 if task_id in task_queue else 0


def _ensure_queue_worker():
    global _queue_worker_running
    if not _queue_worker_running:
        _queue_worker_running = True
        asyncio.create_task(_queue_worker())


async def _queue_worker():
    """Run queued tasks one at a time, in order, until the queue is empty."""
    global _queue_worker_running, active_task_id
    try:
        while task_queue:
            task_id = task_queue.pop(0)
            t = tasks.get(task_id)
            if not t or t.status == "stopped":
                continue
            active_task_id = task_id
            payload = task_inputs.get(task_id)
            if payload is None:
                continue
            try:
                if isinstance(payload, list):
                    await _run_rescan(task_id, payload)
                else:
                    await _run_task(task_id, payload)
            except Exception:
                logger.exception("Queue worker: task %s crashed", task_id)
            finally:
                active_task_id = None
    finally:
        _queue_worker_running = False


@app.get("/api/queue")
async def get_queue():
    """Return all queued/running tasks with their position and status."""
    items = []
    for pos, tid in enumerate(task_queue):
        t = tasks.get(tid)
        if t:
            items.append({"task_id": tid, "name": t.name, "status": t.status, "position": pos + 1})
    # active (running) task shown first if not already in queue
    if active_task_id and active_task_id in tasks and active_task_id not in task_queue:
        t = tasks[active_task_id]
        items.insert(0, {"task_id": active_task_id, "name": t.name, "status": t.status, "position": 0})
    return {"queue": items, "active": active_task_id}


async def _run_task(task_id: str, input_data: InputData):
    from datetime import datetime
    from config import SINGLE_CONV_BUDGET_S
    tasks[task_id].status = "running"
    task_started_at = datetime.now()
    task_started[task_id] = task_started_at
    try:
        page = await browser_manager.open_tiktok()

        # ── Phase 0: Serial submit + advance each to "正在生成视频" ──
        submitted_titles: list[str] = []
        dead_titles: list[str] = []
        pending_advance_titles: list[str] = []

        for i in range(input_data.video_count):
            if tasks[task_id].status == "stopped":
                logger.info("Task %s stopped by user", task_id)
                break

            trend_idx = input_data.start_trend_index + i
            tasks[task_id].current_video = i + 1
            tasks[task_id].message = f"[{i+1}/{input_data.video_count}] 提交中..."
            await _broadcast(task_id, tasks[task_id].model_dump())

            async def on_progress(msg: str):
                tasks[task_id].message = f"[{i+1}/{input_data.video_count}] {msg}"
                await _broadcast(task_id, tasks[task_id].model_dump())

            # Submit: fill prompt, upload images, select trend, send
            try:
                title = await run_scripted_steps(page, input_data, trend_index=trend_idx, on_progress=on_progress)
            except ImageUploadFailed as e:
                logger.warning("Round %d image upload failed: %s", i+1, e)
                tasks[task_id].message = f"[{i+1}/{input_data.video_count}] 图片上传失败，跳过"
                await _broadcast(task_id, tasks[task_id].model_dump())
                continue
            except Exception as e:
                logger.warning("Round %d scripted steps failed: %s", i+1, e)
                continue

            if not title:
                logger.warning("Round %d returned no title (pre-send failure), skipping", i+1)
                continue

            submitted_titles.append(title)
            logger.info("Round %d: send successful, title=%r, entering advance phase", i+1, title)

            # Advance to generating state
            tasks[task_id].message = f"[{i+1}/{input_data.video_count}] 等待进入生成状态..."
            await _broadcast(task_id, tasks[task_id].model_dump())

            outcome = await advance_single_conversation(page, budget_s=SINGLE_CONV_BUDGET_S, on_progress=on_progress)
            logger.info("Round %d: advance outcome=%s", i+1, outcome)
            if outcome == "generating":
                tasks[task_id].message = f"[{i+1}/{input_data.video_count}] 已进入生成状态"
                await _broadcast(task_id, tasks[task_id].model_dump())
            elif outcome == "dead":
                dead_titles.append(title)
                tasks[task_id].message = f"[{i+1}/{input_data.video_count}] 页面卡死，跳过"
                await _broadcast(task_id, tasks[task_id].model_dump())
            else:  # needs_more_time
                pending_advance_titles.append(title)
                tasks[task_id].message = f"[{i+1}/{input_data.video_count}] 超时未确认生成，留待后续检查"
                await _broadcast(task_id, tasks[task_id].model_dump())

        # ── Phase 1: Download + advance pending (parallel loop) ──
        if tasks[task_id].status == "stopped":
            return

        # Mark the end of the submission phase. Since the queue runs tasks
        # serially, [task_started_at, submit_end_at] uniquely bounds this task's
        # videos and won't overlap later tasks.
        submit_end_at = datetime.now()
        task_submit_end[task_id] = submit_end_at

        effective_count = len(submitted_titles) - len(dead_titles)
        if effective_count == 0:
            tasks[task_id].status = "failed"
            tasks[task_id].message = "所有提交都失败，无任务可下载"
            await _broadcast(task_id, tasks[task_id].model_dump())
            return

        tasks[task_id].message = f"提交完成({len(submitted_titles)}个)，进入下载+补救循环..."
        await _broadcast(task_id, tasks[task_id].model_dump())
        logger.info("Task %s: %d submitted, %d dead, %d pending, started at %s",
                    task_id, len(submitted_titles), len(dead_titles), len(pending_advance_titles), task_started_at)

        async def on_download_progress(msg: str):
            tasks[task_id].message = msg
            await _broadcast(task_id, tasks[task_id].model_dump())

        results = await download_and_advance_loop(
            page, task_id, task_started_at,
            submitted_titles=submitted_titles,
            dead_titles=dead_titles,
            pending_advance_titles=pending_advance_titles,
            on_progress=on_download_progress,
            submit_end_at=submit_end_at,
        )
        tasks[task_id].result_paths = results
        _archive_results(task_id, results, task_started_at, submit_end_at)

        tasks[task_id].status = "completed"
        tasks[task_id].message = f"全部完成! 共下载 {len(results)} 个视频"
    except Exception as e:
        import traceback
        tb = traceback.format_exc()
        tasks[task_id].status = "failed"
        tasks[task_id].message = f"{type(e).__name__}: {e}\n{tb}"
        logger.exception("Task %s failed", task_id)
    await _broadcast(task_id, tasks[task_id].model_dump())


def _archive_results(task_id: str, results: list[str], started_at, submit_end_at=None):
    """Persist a task's downloaded files to results.json, keyed by task."""
    files = []
    for p in results:
        name = Path(p).stem  # e.g. "Creative agent_20260530..."
        files.append({"cid": name, "filename": Path(p).name, "path": p})
    t = tasks.get(task_id)
    display_name = (t.name if t else "") or task_id
    end_str = submit_end_at.strftime("%Y-%m-%d %H:%M:%S") if submit_end_at else ""
    store.save_result(task_id, display_name, started_at.strftime("%Y-%m-%d %H:%M:%S"), files, submit_end=end_str)


async def _run_rescan(rescan_id: str, target_task_ids: list[str]):
    """Re-probe TikTok history for new downloads for the given archived tasks."""
    from datetime import datetime
    from browser.history import rescan_downloads

    tasks[rescan_id].status = "running"
    tasks[rescan_id].message = "重新探测下载中..."
    await _broadcast(rescan_id, tasks[rescan_id].model_dump())

    total_new = 0
    try:
        page = await browser_manager.open_tiktok()
        for tid in target_task_ids:
            entry = store.get_result(tid)
            if not entry:
                continue
            # window start = task's recorded time
            try:
                started_at = datetime.strptime(entry.get("time", ""), "%Y-%m-%d %H:%M:%S")
            except Exception:
                started_at = datetime.now()
            # window end = submission end if recorded (keeps rescan from grabbing
            # later tasks' videos), else None for legacy entries
            submit_end_at = None
            if entry.get("submit_end"):
                try:
                    submit_end_at = datetime.strptime(entry["submit_end"], "%Y-%m-%d %H:%M:%S")
                except Exception:
                    submit_end_at = None
            existing_cids = {f.get("cid") for f in entry.get("files", [])}

            async def on_prog(msg: str):
                tasks[rescan_id].message = f"[{entry.get('name','')}] {msg}"
                await _broadcast(rescan_id, tasks[rescan_id].model_dump())

            new_files = await rescan_downloads(page, started_at, existing_cids, on_progress=on_prog, submit_end_at=submit_end_at)
            if new_files:
                files = [{"cid": Path(p).stem, "filename": Path(p).name, "path": p} for p in new_files]
                store.save_result(tid, entry.get("name", tid), entry.get("time", ""), files)
                total_new += len(new_files)

        tasks[rescan_id].status = "completed"
        tasks[rescan_id].message = f"探测完成，新增 {total_new} 个视频"
    except Exception as e:
        import traceback
        tasks[rescan_id].status = "failed"
        tasks[rescan_id].message = f"{type(e).__name__}: {e}"
        logger.exception("Rescan %s failed", rescan_id)
    tasks[rescan_id].result_paths = []
    await _broadcast(rescan_id, tasks[rescan_id].model_dump())


@app.get("/api/run/{task_id}/status")
async def task_status(task_id: str):
    if task_id not in tasks:
        return JSONResponse({"error": "Not found"}, status_code=404)
    return tasks[task_id].model_dump()


@app.post("/api/run/{task_id}/stop")
async def stop_task(task_id: str):
    t = tasks.get(task_id)
    if not t:
        return JSONResponse({"error": "Not found"}, status_code=404)
    t.status = "stopped"
    t.message = "用户终止任务"
    # If still waiting in the queue, drop it so the worker skips it.
    if task_id in task_queue:
        task_queue.remove(task_id)
    await _broadcast(task_id, t.model_dump())
    return {"status": "stopped"}


@app.get("/api/run/{task_id}/results")
async def task_results(task_id: str):
    t = tasks.get(task_id)
    if not t:
        return JSONResponse({"error": "Not found"}, status_code=404)
    return {"results": [{"index": i + 1, "path": p} for i, p in enumerate(t.result_paths)]}


@app.get("/api/run/{task_id}/result/{index}")
async def task_result_download(task_id: str, index: int):
    t = tasks.get(task_id)
    if not t or index < 1 or index > len(t.result_paths):
        return JSONResponse({"error": "No result"}, status_code=404)
    path = t.result_paths[index - 1]
    return FileResponse(path, filename=Path(path).name)


# --- Template API ---

@app.get("/api/template")
async def get_template_api():
    return {"text": get_template(), "is_default": store.load_template() is None}


@app.post("/api/template")
async def save_template_api(text: str = Form(...)):
    store.save_template(text)
    return {"status": "saved"}


@app.post("/api/template/reset")
async def reset_template_api():
    store.clear_template()
    return {"text": DEFAULT_TEMPLATE, "status": "reset"}


# --- History API ---

@app.get("/api/history")
async def get_history_api():
    return {"history": store.load_history()}


@app.post("/api/history")
async def add_history_api(
    product_name: str = Form(""),
    product_price: str = Form(""),
    product_details: str = Form(""),
    selling_points: str = Form(""),
    product_link: str = Form(""),
    country: str = Form(""),
    language: str = Form(""),
    subtitle_enabled: bool = Form(True),
    category: str = Form(""),
    sub_category: str = Form(""),
    video_count: int = Form(1),
    start_trend_index: int = Form(0),
    image_paths: str = Form(""),
    video_paths: str = Form(""),
    custom_prompt: str = Form(""),
    prompt: str = Form(""),
):
    from datetime import datetime
    item = {
        "id": uuid.uuid4().hex[:10],
        "time": datetime.now().strftime("%Y/%m/%d %H:%M:%S"),
        "favorite": False,
        "prompt": prompt or custom_prompt,
        "product_name": product_name,
        "product_price": product_price,
        "product_details": product_details,
        "selling_points": selling_points,
        "product_link": product_link,
        "country": country,
        "language": language,
        "subtitle_enabled": subtitle_enabled,
        "category": category,
        "sub_category": sub_category,
        "video_count": video_count,
        "start_trend_index": start_trend_index,
        "image_paths": [p.strip() for p in image_paths.split(",") if p.strip()],
        "video_paths": [p.strip() for p in video_paths.split(",") if p.strip()],
        "custom_prompt": custom_prompt,
    }
    store.add_history(item)
    return {"status": "saved", "id": item["id"]}


@app.delete("/api/history/{item_id}")
async def delete_history_api(item_id: str):
    store.delete_history(item_id)
    return {"status": "deleted"}


@app.post("/api/history/{item_id}/favorite")
async def toggle_favorite_api(item_id: str):
    store.toggle_favorite(item_id)
    item = store.get_history_item(item_id)
    return {"status": "ok", "favorite": item.get("favorite", False) if item else False}


# --- Download center API ---

@app.get("/api/results")
async def get_results_api():
    """All archived download results grouped by task."""
    results = store.load_results()
    grouped = []
    for task_id, entry in results.items():
        files = [
            {"cid": f.get("cid"), "filename": f.get("filename"),
             "url": f"/api/results/{task_id}/file/{i}", "is_new": False}
            for i, f in enumerate(entry.get("files", []))
        ]
        grouped.append({
            "task_id": task_id,
            "name": entry.get("name", task_id),
            "time": entry.get("time", ""),
            "files": files,
        })
    # newest first by time string
    grouped.sort(key=lambda g: g.get("time", ""), reverse=True)
    return {"results": grouped}


@app.get("/api/results/{task_id}/file/{index}")
async def download_result_file(task_id: str, index: int):
    entry = store.get_result(task_id)
    if not entry:
        return JSONResponse({"error": "Not found"}, status_code=404)
    files = entry.get("files", [])
    if index < 0 or index >= len(files):
        return JSONResponse({"error": "No such file"}, status_code=404)
    path = files[index].get("path")
    if not path or not Path(path).exists():
        return JSONResponse({"error": "File missing"}, status_code=404)
    return FileResponse(path, filename=files[index].get("filename"))


def _safe_name(s: str) -> str:
    """Sanitize a task name for use in a zip filename / folder."""
    import re
    s = re.sub(r'[\\/:*?"<>|]+', "_", (s or "").strip())
    return s[:60] or "task"


def _build_zip(task_ids: list[str], group_by_task: bool) -> tuple[str, str] | None:
    """Build a zip of the given tasks' video files. Returns (zip_path, download_name)."""
    import zipfile
    from datetime import datetime

    tmp_dir = DATA_DIR / "_tmp"
    tmp_dir.mkdir(exist_ok=True)
    results = store.load_results()
    added = 0
    zip_path = tmp_dir / f"videos_{datetime.now().strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:6]}.zip"

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_STORED) as zf:
        for tid in task_ids:
            entry = results.get(tid)
            if not entry:
                continue
            folder = _safe_name(entry.get("name", tid)) if group_by_task else ""
            for f in entry.get("files", []):
                p = f.get("path")
                if not p or not Path(p).exists():
                    continue
                arcname = f"{folder}/{f.get('filename')}" if folder else f.get("filename")
                zf.write(p, arcname)
                added += 1

    if added == 0:
        try:
            zip_path.unlink()
        except Exception:
            pass
        return None

    if len(task_ids) == 1:
        entry = results.get(task_ids[0], {})
        dl_name = _safe_name(entry.get("name", task_ids[0])) + ".zip"
    else:
        dl_name = f"videos_{len(task_ids)}tasks.zip"
    return str(zip_path), dl_name


@app.get("/api/results/{task_id}/zip")
async def download_task_zip(task_id: str):
    """Download all of one task's videos as a single zip."""
    built = _build_zip([task_id], group_by_task=False)
    if not built:
        return JSONResponse({"error": "该任务没有可打包的视频文件"}, status_code=404)
    zip_path, dl_name = built
    return FileResponse(zip_path, filename=dl_name, media_type="application/zip",
                        background=_cleanup_task(zip_path))


@app.post("/api/results/zip")
async def download_multi_zip(task_ids: str = Form("")):
    """Download multiple tasks' videos as one zip (one subfolder per task)."""
    ids = [i.strip() for i in task_ids.split(",") if i.strip()]
    if not ids:
        return JSONResponse({"error": "no task_ids"}, status_code=400)
    built = _build_zip(ids, group_by_task=True)
    if not built:
        return JSONResponse({"error": "所选任务没有可打包的视频文件"}, status_code=404)
    zip_path, dl_name = built
    return FileResponse(zip_path, filename=dl_name, media_type="application/zip",
                        background=_cleanup_task(zip_path))


def _cleanup_task(path: str):
    """Return a BackgroundTask that deletes the temp zip after the response sends."""
    from starlette.background import BackgroundTask

    def _rm():
        try:
            os.remove(path)
        except Exception:
            pass
    return BackgroundTask(_rm)


@app.post("/api/results/rescan")
async def rescan_results_api(task_ids: str = Form("")):
    """Re-probe downloads for given tasks. Queues a rescan job (browser-exclusive)."""
    ids = [i.strip() for i in task_ids.split(",") if i.strip()]
    if not ids:
        return JSONResponse({"error": "no task_ids"}, status_code=400)
    rescan_id = "rescan_" + uuid.uuid4().hex[:8]
    tasks[rescan_id] = TaskStatus(
        task_id=rescan_id, status="queued", name="重新探测下载",
        total_videos=len(ids), message="排队中...",
    )
    task_inputs[rescan_id] = ids  # store the id list as the "input"
    task_queue.append(rescan_id)
    _ensure_queue_worker()
    return {"task_id": rescan_id, "status": "queued", "position": _queue_position(rescan_id)}


# --- WebSocket ---

@app.websocket("/ws/{task_id}")
async def websocket_endpoint(websocket: WebSocket, task_id: str):
    await websocket.accept()
    ws_connections.setdefault(task_id, []).append(websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        ws_connections[task_id].remove(websocket)


async def _broadcast(task_id: str, data: dict):
    import json
    for ws in ws_connections.get(task_id, []):
        try:
            await ws.send_text(json.dumps(data, ensure_ascii=False))
        except Exception:
            pass


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="127.0.0.1", port=8000, reload=True)
