import io

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.main import app


@pytest.fixture(scope="module")
def client(monkeypatch_module):
    # Force in-memory storage so tests never touch Azure
    monkeypatch_module.delenv("AZURE_STORAGE_CONNECTION_STRING", raising=False)
    with TestClient(app) as c:  # "with" runs the lifespan (model loading)
        yield c


@pytest.fixture(scope="module")
def monkeypatch_module():
    mp = pytest.MonkeyPatch()
    yield mp
    mp.undo()


def make_image(fmt="JPEG", size=(320, 240), color=(200, 30, 30)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format=fmt)
    return buf.getvalue()


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["storage"] == "memory"
    assert body["version"]
    assert body["revision"] == "local"
    assert body["replica"]


def test_favicon(client):
    r = client.get("/favicon.ico")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("image/svg+xml")


def test_index_page(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "Image Recognition API" in r.text


@pytest.mark.parametrize("fmt", ["JPEG", "PNG"])
def test_predict_returns_top5(client, fmt):
    r = client.post("/predict", files={"file": (f"red.{fmt.lower()}", make_image(fmt), "image/*")})
    assert r.status_code == 200
    body = r.json()
    preds = body["predictions"]
    assert len(preds) == 5
    assert all(0.0 <= p["confidence"] <= 1.0 for p in preds)
    assert preds == sorted(preds, key=lambda p: p["confidence"], reverse=True)
    assert body["stored"] is True
    assert body["served_by"]


def test_predict_rejects_non_image(client):
    r = client.post("/predict", files={"file": ("notes.txt", b"hello world", "text/plain")})
    assert r.status_code == 400


def test_predict_rejects_empty_file(client):
    r = client.post("/predict", files={"file": ("empty.jpg", b"", "image/jpeg")})
    assert r.status_code == 400


def test_predict_rejects_too_large(client):
    big = b"0" * (5 * 1024 * 1024 + 1)
    r = client.post("/predict", files={"file": ("big.jpg", big, "image/jpeg")})
    assert r.status_code == 413


def test_history_contains_latest_prediction(client):
    r = client.post("/predict", files={"file": ("latest.png", make_image("PNG"), "image/png")})
    pred_id = r.json()["id"]
    history = client.get("/history?limit=5").json()
    assert history[0]["id"] == pred_id


def test_get_image_returns_uploaded_bytes(client):
    original = make_image("PNG", color=(10, 120, 80))
    pred_id = client.post("/predict", files={"file": ("g.png", original, "image/png")}).json()["id"]
    r = client.get(f"/images/{pred_id}")
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/png"
    assert r.content == original


def test_get_image_unknown_and_invalid_ids(client):
    assert client.get(f"/images/{'0' * 32}").status_code == 404
    assert client.get("/images/..%2F..%2Fetc%2Fpasswd").status_code in (404, 422)
    assert client.get("/images/not-a-valid-id").status_code == 422
