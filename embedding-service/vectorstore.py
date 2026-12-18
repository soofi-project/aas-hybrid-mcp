"""Weaviate client — singleton connection and collection operations."""

import logging
import os
import re
from dataclasses import dataclass
from typing import Sequence

import weaviate
import weaviate.collections.classes.config as wvc
import weaviate.collections.classes.data as wcd
import weaviate.collections.classes.filters as wvf

from config import (
    WEAVIATE_HOST,
    WEAVIATE_HTTP_PORT,
    WEAVIATE_GRPC_PORT,
    WEAVIATE_COLLECTION,
)

log = logging.getLogger(__name__)


def _get_collection_name(base: str) -> str:
    """Build model-aware collection name from base + EMBEDDING_MODEL slug.

    Embeddings from different models are incompatible, so each model gets its
    own collection.  Changing EMBEDDING_MODEL automatically creates a new
    collection; the old one stays untouched for easy rollback.

    The base name is upper-cased (Weaviate auto-cases it to camelCase) and the
    model slug is converted to camelCase so special characters are handled
    cleanly, e.g.  ``text-embedding-3-small`` → ``TextEmbedding3Small``.
    """
    raw = os.environ.get("EMBEDDING_MODEL")
    if not raw or ":" not in raw:
        raise ValueError(
            f"EMBEDDING_MODEL must be set in provider:model format "
            f"(e.g. openai:text-embedding-3-small), got: {raw!r}"
        )
    model = raw.split(":", 1)[1]
    if not model:
        raise ValueError(
            f"EMBEDDING_MODEL must specify a model after the colon "
            f"(e.g. openai:text-embedding-3-small), got: {raw!r}"
        )
    # Weaviate class names must be alphanumeric only.
    base = base[0].upper() + base[1:]
    # Split on hyphens/dots, then Title-Case each part.
    parts = re.split(r'[-\.]', model)
    slug = "".join(p.title() for p in parts)
    # Vectors written by the "openai" provider before it sent text instead of
    # tiktoken ids are wrong for every non-OpenAI model; "V2" keeps them out.
    if raw.split(":", 1)[0] == "openai":
        slug += "V2"
    return f"{base}{slug}"

_client: weaviate.WeaviateClient | None = None


def _get_client() -> weaviate.WeaviateClient:
    """Return a shared Weaviate client, creating it on first call."""
    global _client
    if _client is None or not _client.is_connected():
        log.info(
            "Connecting to Weaviate at %s (http=%d, grpc=%d)",
            WEAVIATE_HOST, WEAVIATE_HTTP_PORT, WEAVIATE_GRPC_PORT,
        )
        _client = weaviate.connect_to_custom(
            http_host=WEAVIATE_HOST,
            http_port=WEAVIATE_HTTP_PORT,
            http_secure=False,
            grpc_host=WEAVIATE_HOST,
            grpc_port=WEAVIATE_GRPC_PORT,
            grpc_secure=False,
            skip_init_checks=True,
        )
    return _client


def _ensure_collection(client: weaviate.WeaviateClient, collection_name: str) -> None:
    """Create the document collection if it does not exist yet."""
    if not client.collections.exists(collection_name):
        log.info("Creating Weaviate collection %s", collection_name)
        client.collections.create(
            name=collection_name,
            vector_config=wvc.Configure.Vectors.self_provided(),
            properties=[
                wvc.Property(name="text", data_type=wvc.DataType.TEXT),
                wvc.Property(name="source", data_type=wvc.DataType.TEXT),
                wvc.Property(name="source_heading", data_type=wvc.DataType.TEXT),
                wvc.Property(name="source_page", data_type=wvc.DataType.INT),
                wvc.Property(name="source_url", data_type=wvc.DataType.TEXT),
                wvc.Property(name="source_filename", data_type=wvc.DataType.TEXT),
                wvc.Property(name="submodel_id", data_type=wvc.DataType.TEXT),
                wvc.Property(name="sm_element_path", data_type=wvc.DataType.TEXT),
                wvc.Property(name="id_short", data_type=wvc.DataType.TEXT),
                wvc.Property(name="content_hash", data_type=wvc.DataType.TEXT),
            ],
        )


def insert_chunks(
    chunks: Sequence[dict[str, object]],
    vectors: Sequence[list[float]],
    source: str,
    source_url: str,
    source_filename: str,
    submodel_id: str,
    sm_element_path: str | None,
    id_short: str,
    content_hash: str,
) -> None:
    """Insert text chunks with pre-computed vectors into Weaviate.

    ``chunks`` is a list of dicts with keys: ``text``, ``heading``, ``page``.
    All chunks from the same source document share the same ``content_hash``,
    so ``has_chunks`` can answer *"is this exact document already ingested?"*
    before the caller pays for PDF conversion and embedding.
    """
    client = _get_client()
    collection_name = _get_collection_name(WEAVIATE_COLLECTION)
    _ensure_collection(client, collection_name)

    collection = client.collections.get(collection_name)
    data_objects = [
        wcd.DataObject(
            properties={
                "text": ch["text"],
                "source": source,
                "source_heading": ch.get("heading", ""),
                "source_page": ch.get("page", 1),
                "source_url": source_url,
                "source_filename": source_filename,
                "submodel_id": submodel_id,
                "sm_element_path": sm_element_path or "",
                "id_short": id_short,
                "content_hash": content_hash,
            },
            vector=v,
        )
        for ch, v in zip(chunks, vectors)
    ]
    collection.data.insert_many(data_objects)
    log.info(
        "Inserted %d chunks for submodel=%s id_short=%s hash=%s",
        len(data_objects), submodel_id, id_short, content_hash[:12],
    )


@dataclass(frozen=True)
class ChunkRef:
    """The identity of one stored chunk: enough to match it exactly and delete it."""

    uuid: str
    submodel_id: str
    sm_element_path: str
    content_hash: str


# One submodel's chunk refs are fetched in a single query; this is Weaviate's
# default QUERY_MAXIMUM_RESULTS. Reaching it would silently truncate the match
# set, so _fetch_refs refuses to continue instead.
_MAX_REFS = 10_000


def path_in_scope(path: str, scope: str | None) -> bool:
    """True if ``path`` is ``scope`` itself or lies below it.

    ``None`` is the whole submodel; an empty scope addresses nothing.

    A bare string match is wrong on both ends: ``Docs`` must not take in
    ``Docs2.Manual``, and ``Manual`` is not part of ``Docs.Manual``. Children
    of a collection follow a dot, children of a list follow a bracket
    (``Documents[0]``), matching the paths ``handlers`` builds.
    """
    if scope is None:
        return True
    return bool(scope) and (path == scope or path.startswith((scope + ".", scope + "[")))


def _fetch_refs(submodel_id: str, scope: str | None = None) -> list[ChunkRef]:
    """Return the chunk refs of exactly this submodel (and below ``scope``, if given).

    ``submodel_id`` and ``sm_element_path`` are word-tokenized TEXT properties,
    so a Weaviate ``equal`` filter is a token-set match, not string equality:
    ``urn:sm:1`` also matches ``urn:sm:1:v2``. The filter only narrows the
    candidates; the exact comparison happens here.
    """
    client = _get_client()
    collection_name = _get_collection_name(WEAVIATE_COLLECTION)
    if not client.collections.exists(collection_name):
        return []

    collection = client.collections.get(collection_name)
    candidates = wvf.Filter.by_property("submodel_id").equal(submodel_id)
    if scope:
        # Every path below the scope contains the scope's tokens, so this only
        # narrows the candidates (and keeps big submodels under the result cap).
        candidates = candidates & wvf.Filter.by_property("sm_element_path").equal(scope)
    result = collection.query.fetch_objects(
        filters=candidates,
        limit=_MAX_REFS,
        return_properties=["submodel_id", "sm_element_path", "content_hash"],
    )
    if len(result.objects) >= _MAX_REFS:
        raise RuntimeError(
            f"more than {_MAX_REFS} chunks match submodel={submodel_id}; "
            "exact matching would be incomplete"
        )
    refs = []
    for obj in result.objects:
        props = obj.properties
        if props.get("submodel_id") != submodel_id:
            continue
        refs.append(
            ChunkRef(
                uuid=str(obj.uuid),
                submodel_id=submodel_id,
                sm_element_path=props.get("sm_element_path") or "",
                content_hash=props.get("content_hash") or "",
            )
        )
    return refs


def list_chunk_refs(submodel_id: str, scope: str | None = None) -> list[ChunkRef]:
    """Chunk refs of a submodel, optionally limited to the subtree below ``scope``."""
    return [r for r in _fetch_refs(submodel_id, scope) if path_in_scope(r.sm_element_path, scope)]


def delete_chunks(refs: Sequence[ChunkRef]) -> None:
    """Delete exactly these chunks, by UUID."""
    if not refs:
        return
    client = _get_client()
    collection = client.collections.get(_get_collection_name(WEAVIATE_COLLECTION))
    result = collection.data.delete_many(
        where=wvf.Filter.by_id().contains_any([r.uuid for r in refs])
    )
    if result.failed:
        # A partial failure must not be acked: the stale chunks would stay for good.
        raise RuntimeError(f"Weaviate failed to delete {result.failed} of {len(refs)} chunks")


def has_chunks(
    submodel_id: str,
    sm_element_path: str | None,
    content_hash: str,
) -> bool:
    """Return True if chunks for this exact (element, content_hash) already exist.

    Used to skip re-ingestion when an UPDATE event arrives but the document
    bytes have not actually changed.
    """
    path = sm_element_path or ""
    return any(
        r.sm_element_path == path and r.content_hash == content_hash
        for r in _fetch_refs(submodel_id, path)
    )


def delete_documents(submodel_id: str, sm_element_path: str | None = None) -> None:
    """Delete the chunks of a submodel, or of the subtree below ``sm_element_path``."""
    refs = list_chunk_refs(submodel_id, sm_element_path)
    delete_chunks(refs)
    log.info(
        "Deleted chunks for submodel=%s smElementPath=%s (%d)",
        submodel_id, sm_element_path, len(refs),
    )
