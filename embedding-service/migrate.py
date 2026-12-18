"""One-time move of the document chunks into the "V2" collection.

Until the "openai" provider sent plain text, langchain sent tiktoken ids, so
every vector of a non-OpenAI model behind an OpenAI-compatible endpoint was
wrong. The fixed provider writes to a new collection (``…V2``, see
``vectorstore._get_collection_name``). This service ingests only on Kafka
events and keeps no list of the PDFs, so a fresh collection would stay empty
until each document happens to change. Instead, the chunks of the old
collection are copied with their properties and a vector recomputed from the
stored ``text`` (the exact string that was embedded at ingestion).

The copy runs in the background, one submodel at a time under the ingest
lock, so events keep flowing between submodels. An event for a submodel not
yet copied copies it first and then applies to the copy. Every copied
submodel is recorded in ``EmbeddingMigration``; recorded submodels are never
copied again, so an event's newer state (or its delete) is not overwritten by
old chunks, and a restart resumes where it stopped. A
submodel that fails repeatedly is recorded as failed and skipped: it is
re-ingested from BaSyx by its next submodel event (an element event restores
only that element). The old collection is kept for a rollback. Until the
copy is done, search sees only the submodels copied so far.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Callable, Sequence

import weaviate
import weaviate.collections.classes.config as wvc
import weaviate.collections.classes.data as wcd
import weaviate.collections.classes.filters as wvf

log = logging.getLogger(__name__)

STATE_COLLECTION = "EmbeddingMigration"
MAX_ATTEMPTS = 3
FIRST_BACKOFF = 10.0
MAX_BACKOFF = 300.0
MAX_CHUNKS_PER_SUBMODEL = 10_000  # Weaviate's default QUERY_MAXIMUM_RESULTS


def legacy_name(current: str) -> str | None:
    """The pre-fix collection for ``current``, or None if the name has no ``V2``."""
    return current[: -len("V2")] if current.endswith("V2") else None


class Migration:
    """Copy ``source`` into ``target`` with new vectors, submodel by submodel."""

    def __init__(
        self,
        get_client: Callable[[], weaviate.WeaviateClient],
        source: str,
        target: str,
        ensure_collection: Callable[[weaviate.WeaviateClient, str], None],
        embed: Callable[[Sequence[str]], list[list[float]]],
        batch_size: int,
        lock: threading.Lock,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.get_client, self.source, self.target = get_client, source, target
        self.ensure_collection, self.embed, self.batch_size = ensure_collection, embed, batch_size
        self.lock, self.sleep = lock, sleep
        self.active = True
        self.loaded = False
        self.recorded: set[str] = set()
        self.failures: dict[str, int] = {}

    # -- state ---------------------------------------------------------------

    def _state(self, client):
        if not client.collections.exists(STATE_COLLECTION):
            client.collections.create(
                name=STATE_COLLECTION,
                vector_config=wvc.Configure.Vectors.self_provided(),
                properties=[
                    wvc.Property(name="target", data_type=wvc.DataType.TEXT),
                    wvc.Property(name="kind", data_type=wvc.DataType.TEXT),
                    wvc.Property(name="submodel_id", data_type=wvc.DataType.TEXT),
                ],
            )
        return client.collections.get(STATE_COLLECTION)

    def _record(self, client, kind: str, submodel_id: str = "") -> None:
        self._state(client).data.insert(
            {"target": self.target, "kind": kind, "submodel_id": submodel_id}
        )
        if submodel_id:
            self.recorded.add(submodel_id)

    def _load(self, client) -> bool:
        """Read the records of this target; True if the copy is finished.

        The caller holds the ingest lock. ``loaded`` is set only after every
        record was read: a half-read set would let an event copy a submodel
        a second time and bring back chunks deleted since the first copy.
        """
        done = False
        recorded: set[str] = set()
        for obj in self._state(client).iterator():
            props = obj.properties
            if props.get("target") != self.target:
                continue
            if props.get("kind") == "done":
                done = True
            elif props.get("submodel_id"):
                recorded.add(props["submodel_id"])
        self.recorded |= recorded
        self.loaded = True
        return done

    def touch(self, submodel_id: str) -> None:
        """Copy ``submodel_id`` now if an event is about to change it.

        Called under the ingest lock before the handler runs, so the event
        applies to the copied state (an element event changes only part of
        a submodel). A failure fails the event, which Kafka retries.
        """
        if not self.active or not submodel_id or submodel_id in self.recorded:
            return
        client = self.get_client()
        if not self.loaded:
            # The records of an earlier run decide; never copy a submodel twice.
            if self._load(client):
                self.active = False
                return
            if submodel_id in self.recorded:
                return
        if client.collections.exists(self.source):
            self.ensure_collection(client, self.target)
            self._migrate_submodel(client, submodel_id)

    def _migrate_submodel(self, client, submodel_id: str) -> int:
        """Copy one submodel and record it; the caller holds the ingest lock."""
        try:
            count = self._copy(client, submodel_id)
        except Exception:
            self.failures[submodel_id] = self.failures.get(submodel_id, 0) + 1
            if self.failures[submodel_id] < MAX_ATTEMPTS:
                raise
            log.exception("Giving up on submodel=%s; it returns with its next event", submodel_id)
            self._record(client, "failed", submodel_id)
            return 0
        self._record(client, "copied", submodel_id)
        return count

    # -- copy ----------------------------------------------------------------

    def _copy(self, client, submodel_id: str) -> int:
        old = client.collections.get(self.source)
        result = old.query.fetch_objects(
            filters=wvf.Filter.by_property("submodel_id").equal(submodel_id),
            limit=MAX_CHUNKS_PER_SUBMODEL,
        )
        if len(result.objects) >= MAX_CHUNKS_PER_SUBMODEL:
            raise RuntimeError(f"more than {MAX_CHUNKS_PER_SUBMODEL} chunks for submodel={submodel_id}")
        # The filter is a token match; compare exactly. Empty texts carry nothing to find.
        objs = [
            o for o in result.objects
            if o.properties.get("submodel_id") == submodel_id and (o.properties.get("text") or "").strip()
        ]
        new = client.collections.get(self.target)
        for i in range(0, len(objs), self.batch_size):
            batch = objs[i : i + self.batch_size]
            vectors = self.embed([o.properties["text"] for o in batch])
            # Same UUIDs: a copy repeated after a crash overwrites, never duplicates.
            ret = new.data.insert_many(
                [wcd.DataObject(properties=dict(o.properties), uuid=o.uuid, vector=v) for o, v in zip(batch, vectors)]
            )
            if ret.has_errors:
                raise RuntimeError(f"Weaviate rejected {len(ret.errors)} chunks of submodel={submodel_id}")
        return len(objs)

    def run_once(self) -> None:
        client = self.get_client()
        with self.lock:  # the event path creates and reads the same collections
            if not client.collections.exists(self.source) or self._load(client):
                self.active = False
                return
            self.ensure_collection(client, self.target)
        submodels = sorted({
            o.properties.get("submodel_id") or ""
            for o in client.collections.get(self.source).iterator(return_properties=["submodel_id"])
        } - {""})
        todo = [s for s in submodels if s not in self.recorded]
        log.info("Migrating %d of %d submodels from %s to %s", len(todo), len(submodels), self.source, self.target)
        for n, submodel_id in enumerate(todo, 1):
            with self.lock:
                if submodel_id in self.recorded:  # an event got there first
                    continue
                count = self._migrate_submodel(client, submodel_id)
            log.info("Migrated submodel %d/%d (%d chunks): %s", n, len(todo), count, submodel_id)
        with self.lock:
            self._record(client, "done")
            self.active = False
        log.info("Migration to %s finished (old collection %s kept)", self.target, self.source)

    def run(self) -> None:
        """``run_once`` until it succeeds, with growing pauses; resumes each time."""
        backoff = FIRST_BACKOFF
        while True:
            try:
                self.run_once()
                return
            except Exception:
                log.exception("Migration to %s interrupted; resuming in %.0fs", self.target, backoff)
                self.sleep(backoff)
                backoff = min(backoff * 2, MAX_BACKOFF)


def start_migration(lock: threading.Lock) -> Migration | None:
    """Start the copy in the background if this deployment needs one.

    Only the "openai" provider changed its vectors, so only it migrates.
    Returns the running migration (the app calls ``touch`` on it per event).
    """
    if os.environ.get("EMBEDDING_MODEL", "").split(":", 1)[0] != "openai":
        return None

    import pdf
    import vectorstore
    from config import EMBEDDING_BATCH_SIZE, WEAVIATE_COLLECTION

    target = vectorstore._get_collection_name(WEAVIATE_COLLECTION)
    source = legacy_name(target)
    if source is None:
        return None
    migration = Migration(
        vectorstore._get_client, source, target, vectorstore._ensure_collection,
        pdf.compute_embeddings, EMBEDDING_BATCH_SIZE, lock,
    )
    threading.Thread(target=migration.run, name="embedding-migration", daemon=True).start()
    return migration
