"""One-time move of the document chunks into the "V2" collection.

Until the "openai" provider sent plain text, langchain sent tiktoken ids, so
every vector of a non-OpenAI model behind an OpenAI-compatible endpoint was
wrong. The fixed provider writes to a new collection (``…V2``, see
``vectorstore._get_collection_name``). This service ingests only on Kafka
events and keeps no list of the PDFs, so a fresh collection would stay empty
until each document happens to change. Instead, every chunk of the old
collection is copied with its properties and a vector recomputed from its
stored ``text`` (the exact string that was embedded at ingestion).

The old collection is kept for a rollback. A marker object records a finished
migration; a run that stopped half-way is detected by the missing marker and
started over, so the copy is never partial. The caller holds the ingest lock
for the whole run, so no event changes either collection meanwhile.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Sequence

import weaviate
import weaviate.collections.classes.config as wvc
import weaviate.collections.classes.data as wcd
import weaviate.collections.classes.filters as wvf

log = logging.getLogger(__name__)

MARKER_COLLECTION = "EmbeddingMigration"
RETRY_INTERVAL = 10


def legacy_name(current: str) -> str | None:
    """The pre-fix collection for ``current``, or None if the name has no ``V2``."""
    return current[: -len("V2")] if current.endswith("V2") else None


def _is_done(client: weaviate.WeaviateClient, target: str) -> bool:
    if not client.collections.exists(MARKER_COLLECTION):
        return False
    result = client.collections.get(MARKER_COLLECTION).query.fetch_objects(
        filters=wvf.Filter.by_property("target").equal(target), limit=10
    )
    return any(o.properties.get("target") == target for o in result.objects)


def _mark_done(client: weaviate.WeaviateClient, target: str, source: str, count: int) -> None:
    if not client.collections.exists(MARKER_COLLECTION):
        client.collections.create(
            name=MARKER_COLLECTION,
            vector_config=wvc.Configure.Vectors.self_provided(),
            properties=[
                wvc.Property(name="target", data_type=wvc.DataType.TEXT),
                wvc.Property(name="source", data_type=wvc.DataType.TEXT),
                wvc.Property(name="count", data_type=wvc.DataType.INT),
            ],
        )
    client.collections.get(MARKER_COLLECTION).data.insert(
        {"target": target, "source": source, "count": count}
    )


def migrate(
    client: weaviate.WeaviateClient,
    target: str,
    ensure_collection: Callable[[weaviate.WeaviateClient, str], None],
    embed: Callable[[Sequence[str]], list[list[float]]],
    batch_size: int,
) -> int:
    """Copy the legacy collection of ``target`` into ``target`` with new vectors.

    Returns the number of chunks copied (0 if there is nothing to migrate).
    """
    source = legacy_name(target)
    if source is None or not client.collections.exists(source) or _is_done(client, target):
        return 0
    if client.collections.exists(target):
        log.warning("Collection %s exists without a finished migration: starting over", target)
        client.collections.delete(target)
    ensure_collection(client, target)

    old = client.collections.get(source)
    new = client.collections.get(target)
    copied = 0
    batch: list = []

    def flush() -> None:
        nonlocal copied
        vectors = embed([o.properties.get("text") or "" for o in batch])
        result = new.data.insert_many(
            [
                wcd.DataObject(properties=dict(o.properties), uuid=o.uuid, vector=v)
                for o, v in zip(batch, vectors)
            ]
        )
        if result.has_errors:
            raise RuntimeError(f"Weaviate rejected {len(result.errors)} chunks while migrating {source}")
        copied += len(batch)
        batch.clear()

    for obj in old.iterator():
        batch.append(obj)
        if len(batch) >= batch_size:
            flush()
    if batch:
        flush()

    _mark_done(client, target, source, copied)
    log.info("Migrated %d chunks from %s to %s (old collection kept)", copied, source, target)
    return copied


def migrate_until_done(
    get_client: Callable[[], weaviate.WeaviateClient],
    target: str,
    ensure_collection: Callable[[weaviate.WeaviateClient, str], None],
    embed: Callable[[Sequence[str]], list[list[float]]],
    batch_size: int,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Run ``migrate`` and retry on any error (Weaviate or the endpoint not up yet)."""
    while True:
        try:
            return migrate(get_client(), target, ensure_collection, embed, batch_size)
        except Exception:
            log.exception("Migration to %s failed; retrying in %ds", target, RETRY_INTERVAL)
            sleep(RETRY_INTERVAL)


def start_migration(lock: threading.Lock) -> None:
    """Take ``lock`` now and release it once the chunks are in the current collection.

    Called at import of the app, before the first request, so no event is handled
    while the copy runs; /health keeps answering. Does nothing for providers
    whose collection name has no ``V2``.
    """
    import pdf
    import vectorstore
    from config import EMBEDDING_BATCH_SIZE, WEAVIATE_COLLECTION

    target = vectorstore._get_collection_name(WEAVIATE_COLLECTION)
    if legacy_name(target) is None:
        return

    def run() -> None:
        try:
            migrate_until_done(
                vectorstore._get_client,
                target,
                vectorstore._ensure_collection,
                pdf.compute_embeddings,
                EMBEDDING_BATCH_SIZE,
            )
        finally:
            lock.release()

    lock.acquire()
    threading.Thread(target=run, name="embedding-migration", daemon=True).start()
