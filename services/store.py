from __future__ import annotations

import json
import logging
import threading
from pathlib import Path

from config import DATA_DIR

logger = logging.getLogger(__name__)

HISTORY_FILE = DATA_DIR / "history.json"
TEMPLATE_FILE = DATA_DIR / "template.json"
RESULTS_FILE = DATA_DIR / "results.json"

HISTORY_MAX = 9999
_lock = threading.Lock()


def _read_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        logger.warning("Failed to read %s: %s", path, e)
        return default


def _write_json(path: Path, data):
    DATA_DIR.mkdir(exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


# ── History ──────────────────────────────────────────────

def load_history() -> list[dict]:
    return _read_json(HISTORY_FILE, [])


def save_history(history: list[dict]):
    with _lock:
        _write_json(HISTORY_FILE, history[:HISTORY_MAX])


def add_history(item: dict) -> list[dict]:
    with _lock:
        history = _read_json(HISTORY_FILE, [])
        history.insert(0, item)
        history = history[:HISTORY_MAX]
        _write_json(HISTORY_FILE, history)
    return history


def delete_history(item_id: str) -> list[dict]:
    with _lock:
        history = [h for h in _read_json(HISTORY_FILE, []) if h.get("id") != item_id]
        _write_json(HISTORY_FILE, history)
    return history


def toggle_favorite(item_id: str) -> list[dict]:
    with _lock:
        history = _read_json(HISTORY_FILE, [])
        for h in history:
            if h.get("id") == item_id:
                h["favorite"] = not h.get("favorite", False)
                break
        _write_json(HISTORY_FILE, history)
    return history


def get_history_item(item_id: str) -> dict | None:
    for h in load_history():
        if h.get("id") == item_id:
            return h
    return None


# ── Template ─────────────────────────────────────────────

def load_template() -> str | None:
    """Return the saved template text, or None if not set (caller uses default)."""
    data = _read_json(TEMPLATE_FILE, None)
    if isinstance(data, dict):
        return data.get("text")
    return None


def save_template(text: str):
    with _lock:
        _write_json(TEMPLATE_FILE, {"text": text})


def clear_template():
    """Remove the saved template so the default takes over again."""
    with _lock:
        if TEMPLATE_FILE.exists():
            TEMPLATE_FILE.unlink()


# ── Download results (indexed by task) ───────────────────

def load_results() -> dict:
    """Return {task_id: {name, time, files:[{cid, filename, path}]}}."""
    return _read_json(RESULTS_FILE, {})


def save_result(task_id: str, name: str, time: str, files: list[dict], submit_end: str = "", mark_new: bool = False):
    """Record/merge a task's downloaded files. files: [{cid, filename, path}].

    If mark_new=True, newly appended files get is_new=True (used by rescan to
    highlight new discoveries). Existing files' is_new flags are cleared.
    """
    with _lock:
        results = _read_json(RESULTS_FILE, {})
        entry = results.get(task_id, {"name": name, "time": time, "files": []})
        entry["name"] = name or entry.get("name", "")
        entry["time"] = time or entry.get("time", "")
        if submit_end:
            entry["submit_end"] = submit_end
        # Clear old is_new flags when adding new batch
        if mark_new:
            for f in entry["files"]:
                f.pop("is_new", None)
        existing_cids = {f.get("cid") for f in entry["files"]}
        for f in files:
            if f.get("cid") not in existing_cids:
                if mark_new:
                    f["is_new"] = True
                entry["files"].append(f)
                existing_cids.add(f.get("cid"))
        results[task_id] = entry
        _write_json(RESULTS_FILE, results)


def get_result(task_id: str) -> dict | None:
    return load_results().get(task_id)


def dedupe_results() -> int:
    """Remove cross-task duplicate videos caused by the old open-ended window.

    Each cid (Creative agent_TIMESTAMP) is assigned to exactly one task: the one
    whose [start, submit_end] window contains the cid's timestamp. If no window
    matches (legacy entries without submit_end, or gaps), assign to the task
    whose start time is the latest one still <= the cid timestamp (the task that
    most plausibly created it). Returns the number of (task, cid) pairs removed.
    """
    import re
    from datetime import datetime

    with _lock:
        results = _read_json(RESULTS_FILE, {})
        if not results:
            return 0

        def to_stamp(s: str):
            for fmt in ("%Y-%m-%d %H:%M:%S",):
                try:
                    return datetime.strptime(s, fmt).strftime("%Y%m%d%H%M%S")
                except Exception:
                    pass
            return None

        # Precompute each task's [start, end] in cid-timestamp form (UTC offset
        # ignored — both cids and recorded times are in the same local frame here
        # only as a fallback; the live path uses UTC consistently).
        task_meta = {}
        for tid, e in results.items():
            start = to_stamp(e.get("time", ""))
            end = to_stamp(e.get("submit_end", "")) if e.get("submit_end") else None
            task_meta[tid] = (start, end)

        # Collect all cids and where they currently appear
        cid_owner = {}  # cid -> chosen task_id
        all_cids = set()
        for tid, e in results.items():
            for f in e.get("files", []):
                all_cids.add(f.get("cid"))

        def cid_ts(cid: str):
            m = re.search(r"(\d{14})", cid or "")
            return m.group(1) if m else None

        for cid in all_cids:
            ts = cid_ts(cid)
            candidates = [tid for tid, e in results.items()
                          if any(f.get("cid") == cid for f in e.get("files", []))]
            if len(candidates) == 1:
                cid_owner[cid] = candidates[0]
                continue
            chosen = None
            # 1) window containment (needs both bounds, with +5min margin already
            #    baked into stored submit_end at save time is not present here, so
            #    compare directly against recorded start/end)
            if ts:
                for tid in candidates:
                    start, end = task_meta.get(tid, (None, None))
                    if start and end and start <= ts <= end:
                        chosen = tid
                        break
            # 2) latest start <= ts
            if not chosen and ts:
                best = None
                for tid in candidates:
                    start, _ = task_meta.get(tid, (None, None))
                    if start and start <= ts and (best is None or start > task_meta[best][0]):
                        best = tid
                chosen = best
            # 3) fallback: first candidate
            cid_owner[cid] = chosen or candidates[0]

        # Rebuild each task's files keeping only owned cids
        removed = 0
        for tid, e in results.items():
            kept = []
            for f in e.get("files", []):
                if cid_owner.get(f.get("cid")) == tid:
                    kept.append(f)
                else:
                    removed += 1
            e["files"] = kept

        _write_json(RESULTS_FILE, results)
        return removed

