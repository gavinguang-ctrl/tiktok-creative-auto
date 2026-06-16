from __future__ import annotations

import asyncio
import re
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

from config import BASE_DIR, UPLOADS_DIR, DOWNLOADS_DIR, DEFAULT_CATEGORIES, DATA_DIR
from browser.manager import browser_manager
from browser import (
    run_scripted_steps,
    download_and_advance_loop, ImageUploadFailed,
    advance_single_conversation,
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
batch_pending: list[str] = []       # task_ids in current batch awaiting execution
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


@app.get("/api/uploads/{filename}")
async def serve_upload(filename: str):
    """Serve an uploaded/auto-filled image from UPLOADS_DIR for thumbnail preview.

    Only basename is honored (no path traversal) and the file must live inside
    UPLOADS_DIR.
    """
    name = Path(filename).name
    fpath = (UPLOADS_DIR / name).resolve()
    try:
        fpath.relative_to(UPLOADS_DIR.resolve())
    except ValueError:
        return JSONResponse({"error": "invalid path"}, status_code=400)
    if not fpath.exists() or not fpath.is_file():
        return JSONResponse({"error": "not found"}, status_code=404)
    return FileResponse(str(fpath))


@app.get("/api/categories")
async def get_categories():
    return {"categories": DEFAULT_CATEGORIES}


@app.post("/api/autofill")
async def autofill_from_product_url(product_url: str = Form(...)):
    """Open products/create, import the URL, grab AI suggestions for description &
    selling points, collect media images, filter out face images, and return the
    fields to pre-fill the form (plus downloaded image paths)."""
    url = (product_url or "").strip()
    if not url:
        return JSONResponse({"error": "缺少产品URL"}, status_code=400)
    from browser.product_create import autofill_from_url
    try:
        page = await browser_manager.open_tiktok()
        result = await autofill_from_url(page, url)
        return result
    except Exception as e:
        logger.exception("autofill failed")
        return JSONResponse({"error": f"{type(e).__name__}: {e}"}, status_code=500)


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
    trend_source: str = Form("top_ads"),
    video_count: int = Form(0),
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
        trend_source=trend_source,
        video_count=max(0, min(video_count, 99)),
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
            trend_source=item.get("trend_source", "top_ads"),
            video_count=max(0, min(int(item.get("video_count", 0) or 0), 99)),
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
    """Run queued tasks. Normal tasks batch their submissions then download once."""
    global _queue_worker_running, active_task_id, batch_pending
    try:
        while task_queue:
            # Drain all consecutive normal (InputData) tasks into a batch.
            # Rescan tasks (payload is list) break the batch and run solo.
            batch_ids: list[str] = []
            while task_queue:
                peek_id = task_queue[0]
                t = tasks.get(peek_id)
                payload = task_inputs.get(peek_id)
                if not t or t.status == "stopped" or payload is None:
                    task_queue.pop(0)
                    continue
                if isinstance(payload, list):
                    # Rescan task — stop batching, handle separately
                    break
                batch_ids.append(task_queue.pop(0))

            if batch_ids:
                batch_pending = batch_ids[:]
                try:
                    await _run_batch(batch_ids)
                except Exception:
                    logger.exception("Queue worker: batch failed")
                finally:
                    active_task_id = None
                    batch_pending = []

            # Run next rescan task if present
            if task_queue:
                peek_id = task_queue[0]
                payload = task_inputs.get(peek_id)
                if isinstance(payload, list):
                    task_id = task_queue.pop(0)
                    t = tasks.get(task_id)
                    if t and t.status != "stopped":
                        active_task_id = task_id
                        try:
                            await _run_rescan(task_id, payload)
                        except Exception:
                            logger.exception("Queue worker: rescan %s crashed", task_id)
                        finally:
                            active_task_id = None
    finally:
        _queue_worker_running = False


async def _run_batch(batch_ids: list[str]):
    """Execute a batch of normal tasks: all Phase 0 first, then one unified Phase 1.

    When only 1 task is in the batch, behavior is identical to the old per-task flow.
    When N>1, all submissions happen sequentially, then a single download loop covers
    all tasks' videos — saving significant time vs N separate download loops.
    """
    global active_task_id
    from datetime import datetime

    page = await browser_manager.open_tiktok()

    # Ensure we're on the BASE chat page (not history, not a specific conversation
    # sub-path like /chat/<id>). The trend dropdown only renders on the base page;
    # after a generation the URL becomes /chat/<conversation_id>, which would break
    # the next trend selection if we don't reset it.
    from config import TIKTOK_CREATIVE_URL
    cur_url = (page.url or "").split("?")[0].rstrip("/")
    on_base_chat = cur_url.endswith("/creativestudio/chat")
    if not on_base_chat:
        logger.info("Navigating to base chat page (was: %s)", page.url)
        await page.goto(TIKTOK_CREATIVE_URL, wait_until="domcontentloaded", timeout=30000)
        await asyncio.sleep(5)

    # Per-task context accumulated during Phase 0
    class TaskCtx:
        def __init__(self, task_id: str, input_data: InputData):
            self.task_id = task_id
            self.input_data = input_data
            self.started_at: datetime | None = None
            self.submit_end_at: datetime | None = None
            self.submitted_titles: list[str] = []
            self.dead_titles: list[str] = []
            self.pending_advance_titles: list[str] = []

    contexts: list[TaskCtx] = []

    # ── Phase 0: Serial submit for each task (with tab cycling) ──
    from config import get_tab_rotation
    from browser.trends import (
        click_tiktok_trend, open_trend_selector, select_tab,
        select_category_tab, select_region, get_card_count,
    )

    for task_id in batch_ids:
        input_data = task_inputs[task_id]
        active_task_id = task_id
        ctx = TaskCtx(task_id, input_data)
        ctx.started_at = datetime.now()
        task_started[task_id] = ctx.started_at
        tasks[task_id].status = "running"
        await _broadcast(task_id, tasks[task_id].model_dump())

        try:
            video_limit = input_data.video_count if input_data.video_count > 0 else 999
            tab_order = get_tab_rotation(input_data.trend_source)
            done_count = 0

            for tab_idx, current_tab in enumerate(tab_order):
                if tasks[task_id].status == "stopped":
                    break
                if done_count >= video_limit:
                    break

                # Determine start index: only first tab uses start_trend_index
                start_idx = input_data.start_trend_index if tab_idx == 0 else 0

                # Get card count by opening modal briefly (before any submission)
                tasks[task_id].message = f"获取卡片数 ({current_tab})..."
                await _broadcast(task_id, tasks[task_id].model_dump())

                try:
                    await click_tiktok_trend(page)
                    await open_trend_selector(page)
                    await select_tab(page, current_tab)
                except Exception as e:
                    logger.warning("Task %s: failed to open tab %s: %s", task_id, current_tab, e)
                    continue

                if input_data.category:
                    await select_category_tab(page, input_data.category)

                if current_tab == "top_ads":
                    from config import COUNTRY_TO_REGION
                    region_candidates = COUNTRY_TO_REGION.get(input_data.country, [])
                    if region_candidates:
                        await select_region(page, region_candidates)

                # Get card count for this tab
                card_count = await get_card_count(page, tab_name=current_tab)
                if card_count == 0:
                    logger.info("Task %s: tab %s has 0 cards, skipping", task_id, current_tab)
                    await page.keyboard.press("Escape")
                    await asyncio.sleep(1)
                    continue

                # Close modal — run_scripted_steps will do the full flow per card
                # (new chat → prompt → images → trend selection → send)
                await page.keyboard.press("Escape")
                await asyncio.sleep(1)
                await page.keyboard.press("Escape")
                await asyncio.sleep(1)

                # Iterate cards in this tab
                for card_idx in range(start_idx, card_count):
                    if tasks[task_id].status == "stopped":
                        break
                    if done_count >= video_limit:
                        break

                    done_count += 1
                    tasks[task_id].current_video = done_count
                    tasks[task_id].total_videos = min(video_limit, 999)
                    tasks[task_id].message = f"[{done_count}/{video_limit if input_data.video_count > 0 else '∞'}] 提交中 ({current_tab} #{card_idx+1})..."
                    await _broadcast(task_id, tasks[task_id].model_dump())

                    async def on_progress(msg: str, _tid=task_id, _done=done_count, _limit=video_limit, _vc=input_data.video_count):
                        tasks[_tid].message = f"[{_done}/{_limit if _vc > 0 else '∞'}] {msg}"
                        await _broadcast(_tid, tasks[_tid].model_dump())

                    try:
                        title = await run_scripted_steps(
                            page, input_data, trend_index=card_idx,
                            on_progress=on_progress,
                            trend_source_override=current_tab,
                        )
                    except ImageUploadFailed as e:
                        logger.warning("Task %s round %d image upload failed: %s", task_id, done_count, e)
                        tasks[task_id].message = f"[{done_count}] 图片上传失败，跳过"
                        await _broadcast(task_id, tasks[task_id].model_dump())
                        continue
                    except Exception as e:
                        logger.warning("Task %s round %d scripted steps failed: %s", task_id, done_count, e)
                        continue

                    if not title:
                        logger.warning("Task %s round %d returned no title, skipping", task_id, done_count)
                        continue

                    ctx.submitted_titles.append(title)
                    logger.info("Task %s round %d: send OK (%s #%d), title=%r", task_id, done_count, current_tab, card_idx+1, title)
                    tasks[task_id].message = f"[{done_count}/{video_limit if input_data.video_count > 0 else '∞'}] 已提交，等待生成..."
                    await _broadcast(task_id, tasks[task_id].model_dump())

                    # Wait for video generation to start before moving to next card
                    async def on_advance_progress(msg: str, _tid=task_id, _done=done_count, _limit=video_limit, _vc=input_data.video_count):
                        tasks[_tid].message = f"[{_done}/{_limit if _vc > 0 else '∞'}] {msg}"
                        await _broadcast(_tid, tasks[_tid].model_dump())

                    advance_result = await advance_single_conversation(
                        page, budget_s=420, on_progress=on_advance_progress
                    )
                    if advance_result == "dead":
                        ctx.dead_titles.append(title)
                        logger.warning("Task %s round %d: advance returned dead", task_id, done_count)
                    elif advance_result == "generating":
                        logger.info("Task %s round %d: video generating", task_id, done_count)
                    else:
                        logger.info("Task %s round %d: advance=%s", task_id, done_count, advance_result)

        except Exception as e:
            import traceback
            tasks[task_id].status = "failed"
            tasks[task_id].message = f"{type(e).__name__}: {e}"
            logger.exception("Task %s Phase 0 failed", task_id)
            await _broadcast(task_id, tasks[task_id].model_dump())
            continue

        ctx.submit_end_at = datetime.now()
        task_submit_end[task_id] = ctx.submit_end_at

        effective = len(ctx.submitted_titles) - len(ctx.dead_titles)
        if effective == 0:
            tasks[task_id].status = "failed"
            tasks[task_id].message = "所有提交都失败，无任务可下载"
            await _broadcast(task_id, tasks[task_id].model_dump())
            continue

        tasks[task_id].message = f"提交完成({len(ctx.submitted_titles)}个)，等待统一下载..."
        await _broadcast(task_id, tasks[task_id].model_dump())
        contexts.append(ctx)

    # ── Phase 1: Unified download loop ──
    valid_contexts = [c for c in contexts if tasks[c.task_id].status != "stopped"]
    if not valid_contexts:
        return

    # Merge all titles and build target_cids for precise download matching
    all_submitted = []
    all_dead = []
    all_pending = []
    earliest_start = min(c.started_at for c in valid_contexts)
    latest_end = max(c.submit_end_at for c in valid_contexts)

    # Build a set of expected cids from submitted titles for precise matching.
    # Sidebar titles may have extra date suffixes (e.g. "Creative agent_20260610034212June 10, 2026, 11:42:12")
    # but the history popup returns just "Creative agent_20260610034212". Extract the clean form.
    all_target_cids: set[str] = set()
    _cid_re = re.compile(r'(Creative agent_\d{14})')
    for ctx in valid_contexts:
        all_submitted.extend(ctx.submitted_titles)
        all_dead.extend(ctx.dead_titles)
        all_pending.extend(ctx.pending_advance_titles)
        for title in ctx.submitted_titles:
            if title and not title.startswith("__sent_"):
                m = _cid_re.search(title)
                if m:
                    all_target_cids.add(m.group(1))
                else:
                    all_target_cids.add(title)

    logger.info("Unified download: %d submitted, %d target_cids, window=[%s..%s]",
                len(all_submitted), len(all_target_cids),
                earliest_start.strftime("%H:%M:%S"), latest_end.strftime("%H:%M:%S"))

    # Use first task as the "active" for queue display, broadcast to all
    active_task_id = valid_contexts[0].task_id
    for ctx in valid_contexts:
        tasks[ctx.task_id].message = f"统一下载中... (共{len(all_submitted)}个视频)"
        await _broadcast(ctx.task_id, tasks[ctx.task_id].model_dump())

    async def on_download_progress(msg: str):
        for ctx in valid_contexts:
            tasks[ctx.task_id].message = msg
            await _broadcast(ctx.task_id, tasks[ctx.task_id].model_dump())

    results = await download_and_advance_loop(
        page, valid_contexts[0].task_id, earliest_start,
        submitted_titles=all_submitted,
        dead_titles=all_dead,
        pending_advance_titles=all_pending,
        on_progress=on_download_progress,
        submit_end_at=latest_end,
        target_cids=all_target_cids if all_target_cids else None,
    )

    # Attribute results back to individual tasks by exact cid match.
    # Each task owns the cids from its submitted_titles list.
    from browser.history import _to_utc_stamp

    for ctx in valid_contexts:
        task_cids = {t for t in ctx.submitted_titles if t and not t.startswith("__sent_")}
        task_results_paths = []
        for p in results:
            cid = Path(p).stem  # e.g. "Creative agent_20260530123456"
            if cid in task_cids:
                task_results_paths.append(p)
            elif not task_cids:
                # Task only has placeholder titles — fall back to time window
                m = re.search(r'(\d{14})', cid)
                if m:
                    w_start = _to_utc_stamp(ctx.started_at, offset_s=-60)
                    w_end = _to_utc_stamp(ctx.submit_end_at, offset_s=300)
                    if w_start <= m.group(1) <= w_end:
                        task_results_paths.append(p)

        tasks[ctx.task_id].result_paths = task_results_paths
        _archive_results(ctx.task_id, task_results_paths, ctx.started_at, ctx.submit_end_at)
        tasks[ctx.task_id].status = "completed"
        tasks[ctx.task_id].message = f"全部完成! 共下载 {len(task_results_paths)} 个视频"
        await _broadcast(ctx.task_id, tasks[ctx.task_id].model_dump())
        logger.info("Task %s completed: %d videos (cid-matched)", ctx.task_id, len(task_results_paths))


@app.get("/api/queue")
async def get_queue():
    """Return all queued/running tasks with their position and status."""
    items = []
    # Show active task first
    if active_task_id and active_task_id in tasks:
        t = tasks[active_task_id]
        items.append({"task_id": active_task_id, "name": t.name, "status": t.status, "position": 0})
    # Show remaining batch_pending tasks (not yet active)
    for tid in batch_pending:
        if tid == active_task_id:
            continue
        t = tasks.get(tid)
        if t and t.status not in ("completed", "failed", "stopped"):
            items.append({"task_id": tid, "name": t.name, "status": t.status, "position": len(items)})
    # Show tasks still in queue (not yet batched)
    for pos, tid in enumerate(task_queue):
        t = tasks.get(tid)
        if t:
            items.append({"task_id": tid, "name": t.name, "status": t.status, "position": len(items)})
    return {"queue": items, "active": active_task_id}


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
    """Re-probe TikTok history for new downloads for the given archived tasks.

    Navigate to history page ONCE, scan cards ONCE, then distribute downloads
    across target tasks. A global_claimed set prevents the same video from being
    re-downloaded/re-counted for multiple tasks.
    """
    from datetime import datetime
    from browser.history import rescan_downloads

    tasks[rescan_id].status = "running"
    tasks[rescan_id].message = "重新探测下载中..."
    await _broadcast(rescan_id, tasks[rescan_id].model_dump())

    total_new = 0
    # Global set: once a cid is claimed by any task in this batch, skip it for the rest
    global_claimed: set[str] = set()
    try:
        page = await browser_manager.open_tiktok()

        # Collect all existing cids from ALL target tasks upfront
        for tid in target_task_ids:
            entry = store.get_result(tid)
            if not entry:
                continue
            for f in entry.get("files", []):
                global_claimed.add(f.get("cid", ""))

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

            async def on_prog(msg: str):
                tasks[rescan_id].message = f"[{entry.get('name','')}] {msg}"
                await _broadcast(rescan_id, tasks[rescan_id].model_dump())

            new_files = await rescan_downloads(
                page, started_at, global_claimed,
                on_progress=on_prog, submit_end_at=submit_end_at,
            )
            if new_files:
                files = [{"cid": Path(p).stem, "filename": Path(p).name, "path": p} for p in new_files]
                store.save_result(tid, entry.get("name", tid), entry.get("time", ""), files, mark_new=True)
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


@app.post("/api/run/stop-all")
async def stop_all_tasks():
    """Stop all tasks and clear the queue."""
    global batch_pending
    stopped = []
    # Clear queue and batch_pending first
    task_queue.clear()
    batch_pending = []
    # Mark every running/queued task as stopped
    for tid, t in tasks.items():
        if t.status in ("running", "queued", "pending"):
            t.status = "stopped"
            t.message = "用户终止所有任务"
            stopped.append(tid)
            await _broadcast(tid, t.model_dump())
    return {"stopped": stopped, "count": len(stopped)}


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
    trend_source: str = Form("top_ads"),
    video_count: int = Form(0),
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
        "trend_source": trend_source,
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
             "url": f"/api/results/{task_id}/file/{i}", "is_new": f.get("is_new", False)}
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
    """Re-probe downloads for given tasks. Empty/all = rescan ALL archived tasks."""
    ids = [i.strip() for i in task_ids.split(",") if i.strip()]
    if not ids:
        # No selection → rescan all tasks that have results
        all_results = store.load_results()
        ids = list(all_results.keys())
    if not ids:
        return JSONResponse({"error": "没有可探测的任务"}, status_code=400)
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
    port = 8000
    if len(sys.argv) > 1 and sys.argv[1].startswith("--port"):
        port = int(sys.argv[1].split("=")[1]) if "=" in sys.argv[1] else int(sys.argv[2])
    elif len(sys.argv) > 1 and sys.argv[1].isdigit():
        port = int(sys.argv[1])
    uvicorn.run("main:app", host="127.0.0.1", port=port, reload=False)
