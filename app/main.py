"""Cloud Image Recognition API - FastAPI entry point."""

import io
import logging
import os
import socket
import sys
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, Path as PathParam, Query, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, Response
from PIL import Image, UnidentifiedImageError
from pydantic import BaseModel

from app.config import load_settings
from app.model import ImageClassifier
from app.storage import create_storage, utc_now_iso

logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                    format="%(asctime)s %(levelname)s %(name)s - %(message)s")
logger = logging.getLogger("api")
# Azure SDK logs every HTTP request with all headers at INFO -> too noisy for Log Analytics
logging.getLogger("azure").setLevel(logging.WARNING)

ALLOWED_FORMATS = {"JPEG", "PNG", "WEBP", "BMP", "GIF"}
Image.MAX_IMAGE_PIXELS = 40_000_000  # protection against decompression bombs
STATIC_DIR = Path(__file__).parent / "static"

VERSION = os.getenv("APP_VERSION", "dev")
# Set by Azure Container Apps for every replica
REVISION = os.getenv("CONTAINER_APP_REVISION", "local")
REPLICA = os.getenv("CONTAINER_APP_REPLICA_NAME") or socket.gethostname()


class Prediction(BaseModel):
    label: str
    confidence: float


class PredictionResponse(BaseModel):
    id: str
    filename: str
    predictions: list[Prediction]
    latency_ms: float
    created_at: str
    served_by: str
    stored: bool = True


class HistoryItem(BaseModel):
    id: str
    filename: str
    predictions: list[Prediction]
    latency_ms: float
    created_at: str
    served_by: str = ""


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = load_settings()
    start = time.perf_counter()
    app.state.settings = settings
    app.state.classifier = ImageClassifier(settings.model_path, settings.labels_path)
    app.state.storage = create_storage(
        settings.storage_connection_string, settings.blob_container, settings.table_name
    )
    logger.info("Startup complete in %.0f ms (storage=%s)",
                (time.perf_counter() - start) * 1000, app.state.storage.name)
    yield


app = FastAPI(
    title="Cloud Image Recognition API",
    description="Upload an image and get top-k ImageNet predictions (MobileNetV2 / ONNX Runtime).",
    version="1.0.0",
    lifespan=lifespan,
)


@app.middleware("http")
async def log_requests(request: Request, call_next):
    start = time.perf_counter()
    response = await call_next(request)
    logger.info("%s %s -> %d (%.1f ms)", request.method, request.url.path,
                response.status_code, (time.perf_counter() - start) * 1000)
    return response


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return FileResponse(STATIC_DIR / "favicon.svg", media_type="image/svg+xml")


@app.get("/health", tags=["system"])
def health(request: Request):
    return {"status": "ok", "version": VERSION, "storage": request.app.state.storage.name,
            "revision": REVISION, "replica": REPLICA}


@app.post("/predict", response_model=PredictionResponse, tags=["inference"])
async def predict(request: Request, file: UploadFile = File(...)):
    settings = request.app.state.settings
    max_bytes = settings.max_upload_mb * 1024 * 1024

    data = await file.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise HTTPException(413, f"File too large (max {settings.max_upload_mb} MB)")
    if not data:
        raise HTTPException(400, "Empty file")

    # Validate by actually decoding the image - don't trust the client's Content-Type
    try:
        image = Image.open(io.BytesIO(data))
        image.load()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        raise HTTPException(400, "File is not a valid image")
    if image.format not in ALLOWED_FORMATS:
        raise HTTPException(415, f"Unsupported image format: {image.format}")

    start = time.perf_counter()
    predictions = await run_in_threadpool(
        request.app.state.classifier.predict, image, settings.top_k
    )
    latency_ms = round((time.perf_counter() - start) * 1000, 1)

    record = {
        "id": uuid.uuid4().hex,
        "filename": file.filename or "upload",
        "predictions": predictions,
        "latency_ms": latency_ms,
        "created_at": utc_now_iso(),
        "served_by": REPLICA,
    }
    logger.info("prediction id=%s label=%s confidence=%.3f inference_ms=%.1f replica=%s",
                record["id"], predictions[0]["label"], predictions[0]["confidence"], latency_ms, REPLICA)

    # Storage failure must not break inference: return the result anyway, flag it
    try:
        content_type = Image.MIME.get(image.format, "application/octet-stream")
        await run_in_threadpool(request.app.state.storage.save, record, data, content_type)
        stored = True
    except Exception:
        logger.exception("Failed to persist prediction id=%s", record["id"])
        stored = False

    return PredictionResponse(**record, stored=stored)


@app.get("/history", response_model=list[HistoryItem], tags=["inference"])
async def history(request: Request, limit: int = Query(10, ge=1, le=50)):
    return await run_in_threadpool(request.app.state.storage.recent, limit)


@app.get("/images/{image_id}", tags=["inference"],
         responses={200: {"content": {"image/*": {}}}, 404: {"description": "Image not found"}})
async def get_image(request: Request,
                    image_id: str = PathParam(pattern=r"^[0-9a-f]{32}$")):
    """Return an uploaded image. The blob container stays private - images are served only via the API."""
    result = await run_in_threadpool(request.app.state.storage.get_image, image_id)
    if result is None:
        raise HTTPException(404, "Image not found")
    data, content_type = result
    # ids are unique and images never change -> safe to cache in the browser
    return Response(data, media_type=content_type,
                    headers={"Cache-Control": "private, max-age=86400"})
