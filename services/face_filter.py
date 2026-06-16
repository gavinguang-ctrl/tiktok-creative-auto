from __future__ import annotations

import logging
from pathlib import Path

logger = logging.getLogger(__name__)

_cascade = None
_profile_cascade = None


def _get_cascades():
    """Lazy-load OpenCV Haar cascades (frontal + profile)."""
    global _cascade, _profile_cascade
    if _cascade is None:
        import cv2
        base = Path(cv2.data.haarcascades)
        _cascade = cv2.CascadeClassifier(str(base / "haarcascade_frontalface_default.xml"))
        _profile_cascade = cv2.CascadeClassifier(str(base / "haarcascade_profileface.xml"))
    return _cascade, _profile_cascade


def has_face(image_path: str) -> bool:
    """Return True if a human face is detected in the image.

    Uses OpenCV Haar frontal + profile cascades. Profile is also flipped to
    catch faces turned the other way.
    """
    try:
        import cv2
        import numpy as np
        # cv2.imread fails on non-ASCII (e.g. Chinese) paths on Windows.
        # Read bytes via numpy then decode, which handles any path.
        with open(image_path, "rb") as f:
            buf = np.frombuffer(f.read(), dtype=np.uint8)
        img = cv2.imdecode(buf, cv2.IMREAD_COLOR)
        if img is None:
            logger.warning("face_filter: cannot decode %s", image_path)
            return False
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        gray = cv2.equalizeHist(gray)
        frontal, profile = _get_cascades()

        faces = frontal.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=5, minSize=(30, 30))
        if len(faces) > 0:
            return True

        prof = profile.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=5, minSize=(30, 30))
        if len(prof) > 0:
            return True

        flipped = cv2.flip(gray, 1)
        prof2 = profile.detectMultiScale(flipped, scaleFactor=1.1, minNeighbors=5, minSize=(30, 30))
        if len(prof2) > 0:
            return True

        return False
    except Exception as e:
        logger.warning("face_filter: detection failed for %s: %s", image_path, e)
        return False


def filter_face_images(image_paths: list[str]) -> tuple[list[str], list[str]]:
    """Split image paths into (kept, removed). Removed = images containing a face."""
    kept: list[str] = []
    removed: list[str] = []
    for p in image_paths:
        if has_face(p):
            removed.append(p)
            logger.info("face_filter: removed (face detected) %s", Path(p).name)
        else:
            kept.append(p)
    return kept, removed
