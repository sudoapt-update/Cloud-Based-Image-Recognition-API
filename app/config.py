"""Application configuration, read from environment variables (12-factor style).

Locally the defaults are enough. In Azure, values are injected as
Container Apps environment variables / secrets.
"""

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    model_path: str
    labels_path: str
    storage_connection_string: str | None  # None -> in-memory history, no blob uploads
    blob_container: str
    table_name: str
    max_upload_mb: int
    top_k: int


def load_settings() -> Settings:
    return Settings(
        model_path=os.getenv("MODEL_PATH", "models/model.onnx"),
        labels_path=os.getenv("LABELS_PATH", "models/synset.txt"),
        storage_connection_string=os.getenv("AZURE_STORAGE_CONNECTION_STRING") or None,
        blob_container=os.getenv("BLOB_CONTAINER", "uploads"),
        table_name=os.getenv("TABLE_NAME", "predictions"),
        max_upload_mb=int(os.getenv("MAX_UPLOAD_MB", "5")),
        top_k=int(os.getenv("TOP_K", "5")),
    )
