from __future__ import annotations

import logging
import threading
from pathlib import Path

logger = logging.getLogger(__name__)

# 12315 project holds the configured Gemini client + key.
_PROJECT_12315 = r"C:\Users\gavin\12315"

_client = None
_model = None
_client_lock = threading.Lock()


def download_public_image(url: str, dest_dir: Path) -> str | None:
    """Download a public image URL via urllib (review CDN needs no auth). Returns path."""
    import urllib.request
    import uuid
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        data = urllib.request.urlopen(req, timeout=20).read()
        if not data or len(data) < 200:
            return None
        # sniff extension
        ext = "webp"
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            ext = "webp"
        elif data[:3] == b"\xff\xd8\xff":
            ext = "jpg"
        elif data[:8] == b"\x89PNG\r\n\x1a\n":
            ext = "png"
        dest_dir.mkdir(exist_ok=True)
        fpath = dest_dir / f"tt_review_{uuid.uuid4().hex[:8]}.{ext}"
        fpath.write_bytes(data)
        return str(fpath)
    except Exception as e:
        logger.warning("download_public_image failed for %s: %s", url, e)
        return None


def _get_client():
    """Lazy-init the Gemini client, reusing the 12315 project's configured key.

    Loads 12315's config.py by file path (not `import config`) so it never
    collides with this project's own config module.
    """
    global _client, _model
    with _client_lock:
        if _client is None:
            import importlib.util
            from google import genai

            cfg_path = Path(_PROJECT_12315) / "config.py"
            spec = importlib.util.spec_from_file_location("_g12315_config", cfg_path)
            cfg = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(cfg)

            kwargs = {"api_key": cfg.GEMINI_API_KEY}
            base_url = getattr(cfg, "GEMINI_BASE_URL", "")
            if base_url:
                kwargs["http_options"] = {"base_url": base_url}
            _client = genai.Client(**kwargs)
            _model = getattr(cfg, "GEMINI_MODEL_TEXT", "gemini-3-flash-preview")
    return _client, _model


_PROMPT = (
    "你是图片审核员。判断这张商品评论图片是否满足两个条件：\n"
    "1. 图中有人的手（手指/手掌）正在拿着或握着商品（手持商品动作）。\n"
    "2. 图中没有出现人脸（任何清晰可辨的人脸都算有脸）。\n"
    "只有同时满足「有手持商品」且「无人脸」才算合格。\n"
    "严格只输出一个JSON对象，不要解释，不要markdown代码块：\n"
    '{"has_hand_holding": true/false, "has_face": true/false, "qualified": true/false}\n'
    "qualified = has_hand_holding 且 not has_face。"
)


def classify_image(image_bytes: bytes, mime: str = "image/webp") -> dict:
    """Ask Gemini whether the image shows a hand holding the product and no face.

    Returns {"has_hand_holding": bool, "has_face": bool, "qualified": bool}.
    On error returns qualified=False.
    """
    import json
    import re
    import time
    last_err = None
    for attempt in range(3):
        try:
            from google.genai import types
            client, model = _get_client()
            resp = client.models.generate_content(
                model=model,
                contents=[
                    types.Part.from_bytes(data=image_bytes, mime_type=mime),
                    _PROMPT,
                ],
                config=types.GenerateContentConfig(
                    http_options=types.HttpOptions(timeout=45_000),  # 45s per call (ms)
                ),
            )
            text = (resp.text or "").strip()
            # Strip code fences if present
            text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.MULTILINE).strip()
            m = re.search(r"\{.*\}", text, re.DOTALL)
            if not m:
                logger.warning("classify_image: no JSON in response: %r", text[:120])
                return {"has_hand_holding": False, "has_face": True, "qualified": False}
            data = json.loads(m.group(0))
            hand = bool(data.get("has_hand_holding"))
            face = bool(data.get("has_face"))
            # Enforce the rule regardless of model's own 'qualified'
            qualified = hand and not face
            return {"has_hand_holding": hand, "has_face": face, "qualified": qualified}
        except Exception as e:
            last_err = e
            logger.warning("classify_image attempt %d failed: %s", attempt + 1, e)
            time.sleep(1.5)
    logger.warning("classify_image gave up after retries: %s", last_err)
    return {"has_hand_holding": False, "has_face": True, "qualified": False}
