"""BOL Extract — 海运提单 → 校验后的结构化数据。

最小可行产品 (MVP v0.1)
运行： uvicorn app:app --reload
"""

from __future__ import annotations

import io
import json
import os
import tempfile
from pathlib import Path

from fastapi import FastAPI, File, UploadFile, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from core import parser, validator, exporter, ocr

app = FastAPI(title="BOL Extract", version="0.1.0")

BASE_DIR = Path(__file__).parent
STATIC_DIR = BASE_DIR / "static"
STATIC_DIR.mkdir(exist_ok=True)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def _load_dotenv():
    """读取本地 .env（KEY=VALUE 逐行），只填充未设置的环境变量。"""
    env_path = BASE_DIR / ".env"
    if not env_path.exists():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if k and v and k not in os.environ:
            os.environ[k] = v


_load_dotenv()


def _llm_config():
    """从 .env / 环境变量读取 LLM 配置（兼容 OpenAI 接口），默认 DeepSeek。"""
    key = os.environ.get("LLM_API_KEY")
    if not key:
        return None
    return {
        "api_key": key,
        "base_url": os.environ.get("LLM_BASE_URL", "https://api.deepseek.com/v1"),
        "model": os.environ.get("LLM_MODEL", "deepseek-chat"),
    }


@app.get("/", response_class=HTMLResponse)
async def landing():
    """公开营销首页。"""
    return (STATIC_DIR / "landing.html").read_text(encoding="utf-8")


@app.get("/app", response_class=HTMLResponse)
async def index():
    """工具页：上传、抽取、校验、导出。"""
    return (STATIC_DIR / "index.html").read_text(encoding="utf-8")


@app.get("/terms", response_class=HTMLResponse)
async def terms():
    return (STATIC_DIR / "terms.html").read_text(encoding="utf-8")


@app.get("/privacy", response_class=HTMLResponse)
async def privacy():
    return (STATIC_DIR / "privacy.html").read_text(encoding="utf-8")


@app.get("/health")
async def health():
    return {"status": "ok", "version": "0.1.0"}


@app.post("/api/extract")
async def extract(file: UploadFile = File(...), fmt: str = "json"):
    if not file.filename or not file.filename.lower().endswith((".pdf", ".png", ".jpg", ".jpeg")):
        return JSONResponse({"error": "仅支持 PDF / PNG / JPG"}, status_code=400)

    content = await file.read()
    suffix = Path(file.filename).suffix
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        tmp.write(content)
        tmp_path = tmp.name

    try:
        if suffix.lower() == ".pdf":
            text = parser.extract_text_with_ocr_fallback(tmp_path)
        else:
            text = ocr.image_to_text(Path(tmp_path))

        if not text.strip():
            return JSONResponse(
                {"error": "未能从此文件提取到任何文字。请确认文件是提单、且不是空白页或无法识别的图片。"},
                status_code=422,
            )

        fields = parser.parse(text, _llm_config())
        validation = validator.run_all_validations(fields)

        if fmt == "json":
            return JSONResponse(json.loads(exporter.to_json(fields, validation)))
        if fmt == "csv":
            buf = io.BytesIO()
            exporter.to_csv(fields, validation, buf)  # type: ignore
            return StreamingResponse(
                io.BytesIO(buf.getvalue()),
                media_type="text/csv",
                headers={"Content-Disposition": 'attachment; filename="bol_data.csv"'},
            )
        if fmt == "xlsx":
            buf = io.BytesIO()
            exporter.to_excel(fields, validation, buf)  # type: ignore
            return StreamingResponse(
                io.BytesIO(buf.getvalue()),
                media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                headers={"Content-Disposition": 'attachment; filename="bol_data.xlsx"'},
            )
        return JSONResponse({"error": "fmt 须为 json/csv/xlsx"}, status_code=400)
    finally:
        Path(tmp_path).unlink(missing_ok=True)


@app.post("/api/demo")
async def demo(fmt: str = "json"):
    """用内置样本跑一遍完整流程，用于无需上传的演示。"""
    sample = BASE_DIR / "samples" / "bol_filled.pdf"
    if not sample.exists():
        return JSONResponse({"error": "示例文件缺失"}, status_code=404)
    text = parser.extract_text_with_ocr_fallback(sample)
    fields = parser.parse(text, _llm_config())
    validation = validator.run_all_validations(fields)
    if fmt == "json":
        return JSONResponse(json.loads(exporter.to_json(fields, validation)))
    if fmt == "csv":
        buf = io.BytesIO()
        exporter.to_csv(fields, validation, buf)  # type: ignore
        return StreamingResponse(io.BytesIO(buf.getvalue()), media_type="text/csv",
                                 headers={"Content-Disposition": 'attachment; filename="bol_data.csv"'})
    if fmt == "xlsx":
        buf = io.BytesIO()
        exporter.to_excel(fields, validation, buf)  # type: ignore
        return StreamingResponse(io.BytesIO(buf.getvalue()),
                                 media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                 headers={"Content-Disposition": 'attachment; filename="bol_data.xlsx"'})
    return JSONResponse({"error": "fmt 须为 json/csv/xlsx"}, status_code=400)
