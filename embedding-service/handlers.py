"""AAS event handlers — process Kafka events for PDF ingestion into Weaviate."""

import base64
import hashlib
import logging
from urllib.parse import quote

import requests

from config import BASYX_PUBLIC_URL, BASYX_SUBMODEL_REPO
from pdf import ChunkData, _strip_page_markers, chunk_text, compute_embeddings, convert_pdf_to_markdown, download_pdf
from vectorstore import delete_chunks, delete_documents, has_chunks, insert_chunks, list_chunk_refs

log = logging.getLogger(__name__)


class PermanentProcessingError(Exception):
    """Raised when an event cannot be processed regardless of retries.

    Examples: corrupt PDF, 404 from BaSyx, no text extracted.
    """


class AttachmentNotFound(PermanentProcessingError):
    """The File element exists but BaSyx has no attachment for it (yet).

    The normal order in BaSyx is: create the File element, then PUT the
    attachment. The attachment PUT produces its own event, which ingests it.
    """


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _is_pdf(element: dict) -> bool:
    """A File that declares a PDF and points at a file.

    BaSyx blanks contentType and value (to a single space) when an attachment
    is removed, so a removed attachment drops out here and its chunks go with
    the next reconcile.
    """
    return (
        element.get("modelType") == "File"
        and "application/pdf" in str(element.get("contentType", "")).lower()
        and bool(str(element.get("value") or "").strip())
    )


def _download_url(url: str | None, submodel_id: str, sm_element_path: str) -> str:
    """Resolve the internal download URL — for fetching the PDF bytes."""
    if url and url.startswith("http"):
        return url
    sm_id_b64 = base64.urlsafe_b64encode(submodel_id.encode()).decode().rstrip("=")
    return f"{BASYX_SUBMODEL_REPO}/submodels/{sm_id_b64}/submodel-elements/{quote(sm_element_path, safe='')}/attachment"


def _public_url(url: str | None, submodel_id: str, sm_element_path: str) -> tuple[str, str]:
    """Return (user_visible_url, filename) for Weaviate metadata.

    For external PDFs: URL is used as-is, filename is the last path segment.
    For BaSyx attachments: URL is built from BASYX_PUBLIC_URL, filename is "attachment".
    Path segments are URL-encoded so that BaSyx idShortPath syntax (e.g.
    ``Documents[0].DigitalFiles[0]``) survives copy/paste into a browser —
    bare ``[``/``]`` are reserved in RFC 3986 and break unencoded links.
    """
    if url and url.startswith("http"):
        filename = url.split("/")[-1].split("?")[0] or "document.pdf"
        return url, filename
    sm_id_b64 = base64.urlsafe_b64encode(submodel_id.encode()).decode().rstrip("=")
    pu = f"{BASYX_PUBLIC_URL}/submodels/{sm_id_b64}/submodel-elements/{quote(sm_element_path, safe='')}/attachment"
    return pu, "attachment"


def _ingest_pdf(
    url: str,
    id_short: str,
    submodel_id: str,
    sm_element_path: str,
) -> None:
    """Download a PDF, convert, chunk, embed, and store in Weaviate.

    `id_short` is the leaf idShort of the element and is stored as Weaviate
    metadata; `sm_element_path` is the full dotted/bracketed BaSyx idShortPath
    and is what's used to build the attachment URLs.

    Idempotent: if chunks with the same content hash already exist for
    (submodel_id, sm_element_path), the ingest is skipped after the
    download + hash step, avoiding the expensive PDF conversion and
    embedding work. Stale chunks from a previous version of the element
    are removed before the fresh ingest.

    Raises:
        PermanentProcessingError: PDF cannot be processed (corrupt, 404, no text).
            Will not succeed on retry.
        Exception: Transient errors (network timeout, service down) bubble up
            unchanged — caller decides whether to retry.
    """
    resolved_dl_url = _download_url(url, submodel_id, sm_element_path)
    public_url, source_filename = _public_url(url, submodel_id, sm_element_path)

    log.info(
        "Ingesting PDF idShort=%s submodel=%s from %s",
        id_short, submodel_id, resolved_dl_url,
    )

    try:
        pdf_bytes = download_pdf(resolved_dl_url)
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code in (404, 410):
            message = f"PDF not found at {resolved_dl_url} (HTTP {exc.response.status_code})"
            # "Not uploaded yet" only holds for BaSyx attachments; an external
            # URL that 404s is an ordinary permanent error.
            if resolved_dl_url == url:
                raise PermanentProcessingError(message) from exc
            raise AttachmentNotFound(message) from exc
        status = exc.response.status_code if exc.response is not None else None
        if status is not None and 400 <= status < 500 and status not in (408, 429):
            # 401/403/... on a File URL will not change by retrying.
            raise PermanentProcessingError(
                f"PDF not accessible at {resolved_dl_url} (HTTP {status})"
            ) from exc
        raise  # 5xx, 408 and 429 are transient

    content_hash = hashlib.sha256(pdf_bytes).hexdigest()

    if has_chunks(submodel_id, sm_element_path, content_hash):
        log.info(
            "Skipping ingest for idShort=%s submodel=%s — content unchanged (hash=%s)",
            id_short, submodel_id, content_hash[:12],
        )
        return

    # Content is new or changed — remove any stale chunks from the previous
    # version of this element before writing the fresh ones.
    delete_documents(submodel_id, sm_element_path)

    try:
        markdown = convert_pdf_to_markdown(pdf_bytes)
    except Exception as exc:
        raise PermanentProcessingError(
            f"Failed to convert PDF {source_filename}: {exc}"
        ) from exc

    chunk_data_list = chunk_text(markdown)

    if not chunk_data_list or all(not cd.text.strip() for cd in chunk_data_list):
        raise PermanentProcessingError(
            f"No text extracted from PDF {source_filename}"
        )

    # Strip page markers from text before embedding (they're metadata, not content)
    chunks_for_embed = [
        {"text": _strip_page_markers(cd.text), "heading": cd.heading, "page": cd.page}
        for cd in chunk_data_list
    ]
    # A chunk of only a page marker is empty now: nothing to find, and an
    # empty string inside a batch is rejected by some endpoints.
    chunks_for_embed = [ch for ch in chunks_for_embed if ch["text"].strip()]
    if not chunks_for_embed:
        raise PermanentProcessingError(f"No text besides page markers in PDF {source_filename}")
    vectors = compute_embeddings([cd["text"] for cd in chunks_for_embed])

    insert_chunks(
        chunks=chunks_for_embed,
        vectors=vectors,
        source="document",
        source_url=public_url,
        source_filename=source_filename,
        submodel_id=submodel_id,
        sm_element_path=sm_element_path,
        id_short=id_short,
        content_hash=content_hash,
    )


# ---------------------------------------------------------------------------
# Subtree reconcile
# ---------------------------------------------------------------------------


def _collect_pdfs(element: dict, path: str, out: list[tuple[str, dict]]) -> None:
    """Collect every PDF File element at or below ``element`` with its full path.

    ``path`` is the idShortPath of ``element`` itself. Children of a
    SubmodelElementCollection are addressed by idShort (``.``), children of a
    SubmodelElementList by index (``[n]``), Entity statements by idShort. For
    collections and lists the children live under "value", not
    "submodelElements".
    """
    if _is_pdf(element):
        out.append((path, element))
    is_list = element.get("modelType") == "SubmodelElementList"
    for key in ("submodelElements", "value", "statements"):
        children = element.get(key)
        if not isinstance(children, list):
            continue
        for i, child in enumerate(children):
            if not isinstance(child, dict) or "modelType" not in child:
                continue
            if is_list:
                child_path = f"{path}[{i}]"
            else:
                id_short = child.get("idShort", "")
                child_path = f"{path}.{id_short}" if path else id_short
            _collect_pdfs(child, child_path, out)


def _sync(event: dict) -> None:
    """Bring the stored chunks in line with the state an event describes.

    One rule for Created and Updated, at submodel or element scope: the payload
    is the new state of the scope. Chunks below the scope whose path no longer
    holds a PDF are deleted, every PDF found is ingested (a no-op when its
    content hash is unchanged). Whether the payload is a File or a container
    does not matter; PDFs are looked for at the leaves.
    """
    submodel_id = event.get("id", "")
    leaves: list[tuple[str, dict]] = []

    if "submodel" in event:
        scope = None
        root_is_pdf = False
        elements = event["submodel"].get("submodelElements")
        if not isinstance(elements, list):
            # No element list at all is "no information", not "no elements":
            # reconciling against it would wipe the submodel.
            log.warning("Ignoring submodel event without submodelElements: submodel=%s", submodel_id)
            return
        for el in elements:
            _collect_pdfs(el, el.get("idShort", ""), leaves)
    elif "smElement" in event:
        el = event["smElement"]
        # Prefer the producer's path over the bare idShort: the submodel walk
        # nests elements ("Documents[0].Manual"), so writing under a flat
        # idShort would leave chunks behind that no later delete can reach.
        scope = event.get("smElementPath") or el.get("idShort", "")
        if not scope:
            # Nothing says which element this is; an empty scope must not
            # reconcile (and delete) anything.
            log.warning("Ignoring element event without path or idShort: submodel=%s", submodel_id)
            return
        root_is_pdf = _is_pdf(el)
        _collect_pdfs(el, scope, leaves)
    else:
        return

    present = {path for path, _ in leaves}
    existing = list_chunk_refs(submodel_id, scope)
    stored_paths = {r.sm_element_path for r in existing}
    stale = [r for r in existing if r.sm_element_path not in present]
    if stale:
        log.info(
            "Removing %d chunks of vanished PDFs for submodel=%s scope=%s",
            len(stale), submodel_id, scope,
        )
        delete_chunks(stale)

    transient: Exception | None = None
    for path, el in leaves:
        try:
            _ingest_pdf(
                url=el.get("value", ""),
                id_short=el.get("idShort", ""),
                submodel_id=submodel_id,
                sm_element_path=path,
            )
        except AttachmentNotFound as exc:
            if root_is_pdf:
                raise
            if path in stored_paths:
                # The payload still declares a PDF, BaSyx has none: inconsistent
                # or transient (replace in flight, storage not ready). The
                # chunks of the last known content stay.
                log.warning("Attachment missing for %s in submodel=%s, keeping its chunks: %s", path, submodel_id, exc)
            else:
                log.info("No attachment yet for %s in submodel=%s: %s", path, submodel_id, exc)
        except PermanentProcessingError as exc:
            # A broken PDF below a container must not stop its siblings. When
            # the event addresses the PDF itself, the caller applies its
            # ON_PROCESSING_ERROR policy.
            if root_is_pdf:
                raise
            log.warning("Skipping unprocessable PDF %s in submodel=%s: %s", path, submodel_id, exc)
        except Exception as exc:
            # Transient (embedding endpoint down, 5xx): finish the siblings, then
            # fail the event so it is retried. The retry skips what is done.
            log.exception("Transient error ingesting %s in submodel=%s", path, submodel_id)
            transient = transient or exc
    if transient is not None:
        raise transient


# ---------------------------------------------------------------------------
# Event handlers (called from app.py)
# ---------------------------------------------------------------------------


def handle_create(event: dict) -> None:
    """Handle CREATED events — ingest PDFs from new submodels or elements."""
    _sync(event)


def handle_update(event: dict) -> None:
    """Handle UPDATED events.

    Same reconcile as CREATED: per-PDF ingest is idempotent on the content hash,
    and chunks of PDFs that vanished from the scope are removed, so an update
    never re-embeds unchanged documents.
    """
    _sync(event)


def handle_delete(event: dict) -> None:
    """Handle DELETED events — remove chunks from Weaviate."""
    submodel_id = event.get("id", "")
    sm_element_path = event.get("smElementPath")
    delete_documents(submodel_id, sm_element_path)
