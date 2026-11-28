"""Persistence layer.

- AzureStorage: uploaded images -> Azure Blob Storage, prediction records -> Azure Table Storage.
- MemoryStorage: fallback when no connection string is configured (local dev, tests).
"""

import json
import logging
import time
from collections import OrderedDict
from datetime import datetime, timezone
from itertools import islice
from typing import Protocol

from azure.core.exceptions import ResourceExistsError, ResourceNotFoundError
from azure.data.tables import TableServiceClient
from azure.storage.blob import BlobServiceClient, ContentSettings

logger = logging.getLogger(__name__)

PARTITION_KEY = "prediction"
MAX_MS = 10**13  # used to build "reverse timestamp" row keys -> newest rows come first


class Storage(Protocol):
    name: str

    def save(self, record: dict, image_bytes: bytes, content_type: str) -> None: ...
    def recent(self, limit: int) -> list[dict]: ...
    def get_image(self, image_id: str) -> tuple[bytes, str] | None: ...


class MemoryStorage:
    name = "memory"

    def __init__(self, max_items: int = 100):
        self.max_items = max_items
        # id -> (record, image_bytes, content_type); insertion order = time order
        self._items: OrderedDict[str, tuple[dict, bytes, str]] = OrderedDict()

    def save(self, record: dict, image_bytes: bytes, content_type: str) -> None:
        self._items[record["id"]] = (record, image_bytes, content_type)
        if len(self._items) > self.max_items:
            self._items.popitem(last=False)  # drop the oldest

    def recent(self, limit: int) -> list[dict]:
        return [record for record, _, _ in islice(reversed(self._items.values()), limit)]

    def get_image(self, image_id: str) -> tuple[bytes, str] | None:
        item = self._items.get(image_id)
        return (item[1], item[2]) if item else None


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
        blob_name = record["id"]  # blob named by prediction id -> direct lookup in get_image()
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
                "served_by": record["served_by"],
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
                "served_by": e.get("served_by", ""),
            }
            for e in islice(entities, limit)
        ]

    def get_image(self, image_id: str) -> tuple[bytes, str] | None:
        try:
            downloader = self.container.download_blob(image_id)
        except ResourceNotFoundError:
            return None
        content_type = downloader.properties.content_settings.content_type
        return downloader.readall(), content_type or "application/octet-stream"


def create_storage(connection_string: str | None, container: str, table: str) -> Storage:
    if not connection_string:
        logger.warning("AZURE_STORAGE_CONNECTION_STRING not set - using in-memory storage")
        return MemoryStorage()
    logger.info("Using Azure Storage (container=%s, table=%s)", container, table)
    return AzureStorage(connection_string, container, table)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
