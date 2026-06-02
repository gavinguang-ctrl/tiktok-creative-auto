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


def save_result(task_id: str, name: str, time: str, files: list[dict]):
    """Record/merge a task's downloaded files. files: [{cid, filename, path}]."""
    with _lock:
        results = _read_json(RESULTS_FILE, {})
        entry = results.get(task_id, {"name": name, "time": time, "files": []})
        entry["name"] = name or entry.get("name", "")
        entry["time"] = time or entry.get("time", "")
        existing_cids = {f.get("cid") for f in entry["files"]}
        for f in files:
            if f.get("cid") not in existing_cids:
                entry["files"].append(f)
                existing_cids.add(f.get("cid"))
        results[task_id] = entry
        _write_json(RESULTS_FILE, results)


def get_result(task_id: str) -> dict | None:
    return load_results().get(task_id)

