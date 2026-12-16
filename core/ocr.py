"""OCR 引擎：扫描件/图片 → 文本。RapidOCR 主，pytesseract 兜底。"""
from __future__ import annotations

from pathlib import Path

_ENGINE = None


def _get_engine():
    global _ENGINE
    if _ENGINE is None:
        from rapidocr_onnxruntime import RapidOCR
        _ENGINE = RapidOCR()
    return _ENGINE


def image_to_text(path: str | Path) -> str:
    """对图片做 OCR，返回按行拼接的文本。"""
    # 1) RapidOCR（纯 Python，按行返回，适合提单）
    try:
        result, _ = _get_engine()(str(path))
        if result:
            return "\n".join(item[1] for item in result)
    except Exception:
        pass
    # 2) 回退 pytesseract（若装了系统引擎）
    try:
        import pytesseract
        from PIL import Image

        return pytesseract.image_to_string(Image.open(path))
    except Exception:
        return ""


def is_available() -> bool:
    """OCR 引擎是否可用。"""
    try:
        _get_engine()
        return True
    except Exception:
        return False
