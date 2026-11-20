"""Persistence layer.

- AzureStorage: uploaded images -> Azure Blob Storage, prediction records -> Azure Table Storage.
- MemoryStorage: fallback when no connection string is configured (local dev, tests).
"""

import json
import logging
import time
from collections import deque
from datetime import datetime, timezone
from itertools import islice
from typing import Protocol

from azure.core.exceptions import ResourceExistsError
from azure.data.tables import TableServiceClient
from azure.storage.blob import BlobServiceClient, ContentSettings

logger = logging.getLogger(__name__)

PARTITION_KEY = "prediction"
MAX_MS = 10**13  # used to build "reverse timestamp" row keys -> newest rows come first


class Storage(Protocol):
    name: str

    def save(self, record: dict, image_bytes: bytes, content_type: str) -> None: ...
    def recent(self, limit: int) -> list[dict]: ...


class MemoryStorage:
    name = "memory"

    def __init__(self, max_items: int = 100):
        self._items: deque[dict] = deque(maxlen=max_items)

    def save(self, record: dict, image_bytes: bytes, content_type: str) -> None:
        self._items.appendleft(record)

    def recent(self, limit: int) -> list[dict]:
        return list(islice(self._items, limit))


class AzureStorage:
    name = "azure"

    def __init__(self, connection_string: str, container: str, table: str):
        blob_service = BlobServiceClient.from_connection_string(connection_string)
        self.container = blob_service.get_container_client(container)
        table_service = TableServiceClient.from_connection_string(connection_string)
        self.table = table_service.get_table_client(table)

        # Idempotent setup: create container/table on first start
        try:
            self.container.create_container()
        except ResourceExistsError:
            pass
        table_service.create_table_if_not_exists(table)

    def save(self, record: dict, image_bytes: bytes, content_type: str) -> None:
        blob_name = f"{record['created_at'][:10]}/{record['id']}"
        self.container.upload_blob(
            blob_name,
            image_bytes,
            overwrite=True,
            content_settings=ContentSettings(content_type=content_type),
        )
        now_ms = int(time.time() * 1000)
        self.table.create_entity(
            {
                "PartitionKey": PARTITION_KEY,
                "RowKey": f"{MAX_MS - now_ms:013d}_{record['id']}",
                "id": record["id"],
                "filename": record["filename"],
                "blob_name": blob_name,
                "top_label": record["predictions"][0]["label"],
                "top_confidence": record["predictions"][0]["confidence"],
                "predictions": json.dumps(record["predictions"]),
                "latency_ms": record["latency_ms"],
                "created_at": record["created_at"],
            }
        )

    def recent(self, limit: int) -> list[dict]:
        entities = self.table.query_entities(
            f"PartitionKey eq '{PARTITION_KEY}'", results_per_page=limit
        )
        return [
            {
                "id": e["id"],
                "filename": e["filename"],
                "predictions": json.loads(e["predictions"]),
                "latency_ms": e["latency_ms"],
                "created_at": e["created_at"],
            }
            for e in islice(entities, limit)
        ]


def create_storage(connection_string: str | None, container: str, table: str) -> Storage:
    if not connection_string:
        logger.warning("AZURE_STORAGE_CONNECTION_STRING not set - using in-memory storage")
        return MemoryStorage()
    logger.info("Using Azure Storage (container=%s, table=%s)", container, table)
    return AzureStorage(connection_string, container, table)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
