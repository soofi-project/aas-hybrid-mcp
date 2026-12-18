"""Submodel Templates Sync — clone IDTA templates, extract metadata, ingest PDFs.

Init container that runs once on stack start:
1. Git clone submodel-templates repo
2. Discover every published version of every template (discovery.py)
3. Extract JSON metadata (index + element structure per version)
4. For the newest version of each template: generate classes, convert the spec PDFs to
   markdown, chunk, embed, insert into Weaviate, push the ConceptDescriptions (switchable)
"""

import base64
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import httpx
import pymupdf4llm
import weaviate
import weaviate.classes.config as wvc
import weaviate.classes.data as wcd
import weaviate.classes.query as wvq
from langchain_core.documents import Document
from langchain_text_splitters import RecursiveCharacterTextSplitter

from collection_names import collection_name
from discovery import (
    discover_templates,
    extract_element_structure,
    extract_metadata,
    files_of_version,
    find_json,
    find_json_v3_0,
    newest_per_template,
    safe_file_name,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

REPO_URL = "https://github.com/admin-shell-io/submodel-templates.git"
WEAVIATE_HOST = os.environ["WEAVIATE_HOST"]
WEAVIATE_HTTP_PORT = int(os.environ["WEAVIATE_PORT"])
WEAVIATE_GRPC_PORT = int(os.environ["WEAVIATE_GRPC_PORT"])
TEMPLATES_OUTPUT_DIR = Path(os.environ["TEMPLATES_OUTPUT_DIR"])
IDTA_COLLECTION_BASE = "IdtaTemplateSpec"

CHUNK_SIZE = int(os.environ["CHUNK_SIZE"])
CHUNK_OVERLAP = int(os.environ["CHUNK_OVERLAP"])
EMBEDDING_BATCH_SIZE = int(os.environ["EMBEDDING_BATCH_SIZE"])

# The generated classes only feed the MCP server's template-conformance check on
# writes; without them it falls back to metamodel-only validation.
GENERATE_TEMPLATE_CLASSES = (
    os.environ.get("GENERATE_TEMPLATE_CLASSES", "true").strip().lower() == "true"
)

CD_REPO_URL = os.environ.get("CD_REPO_URL", "http://aas-environment:8081")
# Whether the template ConceptDescriptions are written into CD_REPO_URL. Explicit, no default:
# a store that holds its own concept descriptions for the same ids would be overwritten by id.
_push = os.environ.get("TEMPLATES_PUSH_CONCEPT_DESCRIPTIONS", "").strip().lower()
if _push not in ("true", "false"):
    raise RuntimeError(
        "TEMPLATES_PUSH_CONCEPT_DESCRIPTIONS must be 'true' or 'false' (push the templates' "
        f"ConceptDescriptions into CD_REPO_URL or not), got: {_push!r}"
    )
PUSH_CONCEPT_DESCRIPTIONS = _push == "true"
# Part of the stored sync hash: a change of what the sync writes for the same IDTA commit
# (discovery, file layout) must trigger a new sync of existing deployments.
SYNC_FORMAT = "versions-1"
BASYX_TIMEOUT = 30.0

WEAVIATE_RETRY_INTERVAL = 5
WEAVIATE_TIMEOUT = 120


def _idta_collection() -> str:
    """Actual Weaviate collection for the configured embedding model.

    The reader (mcp-server) looks the templates up under exactly this
    name, so writing to the bare base name left every vector search
    empty while the index still looked fine.
    """
    return collection_name(IDTA_COLLECTION_BASE)


# ---------------------------------------------------------------------------
# Embedding model (mirrors embedding-service/config.py)
# ---------------------------------------------------------------------------

_embedding_model = None


def _get_embedding_model():
    global _embedding_model
    if _embedding_model is not None:
        return _embedding_model

    embedding_config = os.getenv("EMBEDDING_MODEL")
    if not embedding_config:
        raise ValueError("EMBEDDING_MODEL not set (expected format: provider:model)")

    if ":" not in embedding_config:
        raise ValueError(
            f"EMBEDDING_MODEL must be in provider:model format, got: {embedding_config}"
        )

    provider, model = embedding_config.split(":", 1)

    if provider == "ollama":
        from langchain_ollama import OllamaEmbeddings

        ollama_host = os.getenv("OLLAMA_HOST", "http://host.docker.internal:11434")
        log.info("Using embedding model ollama:%s at %s", model, ollama_host)
        _embedding_model = OllamaEmbeddings(model=model, base_url=ollama_host)
        return _embedding_model

    from langchain_google_genai import GoogleGenerativeAIEmbeddings
    from langchain_openai import OpenAIEmbeddings
    from langchain_voyageai import VoyageAIEmbeddings

    providers = {
        "openai": ("OPENAI_API_KEY", lambda key: OpenAIEmbeddings(model=model, api_key=key, check_embedding_ctx_length=False)),
        "google_genai": ("GOOGLE_API_KEY", lambda key: GoogleGenerativeAIEmbeddings(model=model, google_api_key=key)),
        "voyageai": ("VOYAGE_API_KEY", lambda key: VoyageAIEmbeddings(model=model, api_key=key)),
    }

    if provider not in providers:
        supported = ", ".join(["ollama", *providers.keys()])
        raise ValueError(f"Unknown embedding provider: {provider} (supported: {supported})")

    env_var, factory = providers[provider]
    api_key = os.getenv(env_var)
    if not api_key:
        raise ValueError(f"API key {env_var} not set for provider {provider}")

    log.info("Using embedding model %s:%s", provider, model)
    _embedding_model = factory(api_key)
    return _embedding_model


# ---------------------------------------------------------------------------
# Git clone
# ---------------------------------------------------------------------------


def clone_repo(target: Path) -> Path:
    """Shallow-clone the submodel-templates repo into target."""
    log.info("Cloning %s", REPO_URL)
    subprocess.run(
        ["git", "clone", "--depth", "1", REPO_URL, str(target)],
        check=True,
        capture_output=True,
        text=True,
    )
    log.info("Cloned into %s", target)
    return target


def get_repo_hash(repo_dir: Path) -> str:
    """Return the HEAD commit SHA of the cloned repo.

    Falls back to "local" when the directory is not a git repository
    (e.g. a plain bind-mount via TEMPLATES_LOCAL_PATH without git metadata).
    In that case the Weaviate idempotency check always runs the full sync on
    first use, then skips it on subsequent restarts once "local" is stored.
    """
    try:
        result = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        )
        return result.stdout.strip()
    except subprocess.CalledProcessError:
        log.info("Directory %s is not a git repo; using hash 'local'", repo_dir)
        return "local"


# ---------------------------------------------------------------------------
# Template discovery
# ---------------------------------------------------------------------------

def discover_custom_templates(custom_dir: Path) -> list[dict]:
    """Discover user-defined templates in a flat directory.

    Scans custom_dir (e.g. /data/user-templates) for JSON files that contain
    submodels with ``kind == "Template"``.  Each qualifying submodel becomes
    an entry in the returned list — the same {name, version, path, json_path}
    shape expected by process_json_templates, generate_classes, ingest_pdfs,
    and push_concept_descriptions.

    If a single ``.json`` file carries multiple template submodels all will
    be returned.  Returns an empty list (no-op) when custom_dir is absent or
    contains no template submodels.
    """
    if not custom_dir.is_dir():
        log.info("Custom templates directory not found: %s — skipping", custom_dir)
        return []

    results: list[dict] = []
    for json_path in sorted(custom_dir.glob("*.json")):
        try:
            data = json.loads(json_path.read_text(encoding="utf-8-sig"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            log.warning("Skipping unparseable file %s", json_path.name)
            continue
        sm = data.get("submodels", [])
        for submodel in sm:
            if submodel.get("kind") != "Template":
                continue
            # Build entry — reuse the same shape as discover_templates.
            # ``path`` points to the JSON file's parent (so _find_pdfs can
            # look for sibling PDFs), and ``json_path`` shortcuts the
            # _find_json call inside process_json_templates.
            ad = submodel.get("administration", {})
            version = ad.get("version", "1")
            revision = ad.get("revision", "0")
            results.append({
                "name": submodel.get("idShort", json_path.stem),
                "version": f"{version}.{revision}",
                "path": json_path.parent,
                "json_path": json_path,
            })

    log.info("Discovered %d custom templates in %s", len(results), custom_dir)
    return results


# ---------------------------------------------------------------------------
# JSON extraction
# ---------------------------------------------------------------------------


def process_json_templates(templates: list[dict], write_index: bool = True) -> list[dict]:
    """Extract metadata and element structure, write one structure file per version.

    Files: ``<name>@<version>.json`` for every version and ``<name>.json`` for the newest one
    of each template (what ``get_template(name)`` of older servers reads). ``index.json`` gets
    one entry per version, unless ``write_index`` is false (custom templates: the merged index
    is written at the end).
    """
    TEMPLATES_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    newest = {(t["name"], t["version"]) for t in newest_per_template(templates)}

    index_entries = []
    for tpl in templates:
        name = tpl["name"]
        version = tpl["version"]
        json_path = Path(tpl["json_path"]) if "json_path" in tpl else find_json(tpl["path"])
        metadata = extract_metadata(json_path) if json_path is not None else None
        if metadata is None:
            log.warning("No readable JSON for template %s %s", name, version)
            index_entries.append({"name": name, "version": version,
                                  "idShort": "", "semanticId": "", "description": ""})
            continue

        entry = {"name": name, "version": version, **metadata}
        index_entries.append(entry)

        data = json.loads(json_path.read_text(encoding="utf-8-sig"))
        submodels = data.get("submodels", [])
        try:
            elements = extract_element_structure(submodels[0]) if submodels else []
        except ValueError as e:
            log.warning("No structure file for %s %s: %s", name, version, e)
            # No stale file of an earlier sync in the persistent volume either.
            (TEMPLATES_OUTPUT_DIR / safe_file_name(name, version)).unlink(missing_ok=True)
            if (name, version) in newest:
                (TEMPLATES_OUTPUT_DIR / safe_file_name(name)).unlink(missing_ok=True)
            continue
        template_data = {**entry, "elements": elements}
        text = json.dumps(template_data, indent=2, ensure_ascii=False)
        (TEMPLATES_OUTPUT_DIR / safe_file_name(name, version)).write_text(text, encoding="utf-8")
        if (name, version) in newest:
            (TEMPLATES_OUTPUT_DIR / safe_file_name(name)).write_text(text, encoding="utf-8")

    if write_index:
        index_path = TEMPLATES_OUTPUT_DIR / "index.json"
        index_path.write_text(json.dumps(index_entries, indent=2, ensure_ascii=False), encoding="utf-8")
        log.info("Wrote index.json with %d template versions", len(index_entries))
    return index_entries


# ---------------------------------------------------------------------------
# PDF processing and Weaviate ingestion
# ---------------------------------------------------------------------------


def _find_pdfs(template_dir: Path) -> list[Path]:
    """Find PDF files in a template version directory.

    If the directory (e.g. patch-level 1/0/1/) has no PDFs, fall back to
    the parent directory (minor-level 1/0/) where spec PDFs often live.
    """
    pdfs = files_of_version(template_dir, "*.pdf") + files_of_version(template_dir, "*.PDF")
    if not pdfs and template_dir.parent.is_dir():
        pdfs = [
            p for p in template_dir.parent.glob("*.pdf")
        ] + [
            p for p in template_dir.parent.glob("*.PDF")
        ]
    return pdfs


def _convert_pdf(pdf_path: Path) -> str:
    """Convert a PDF to markdown using pymupdf4llm."""
    return pymupdf4llm.to_markdown(str(pdf_path))


def _clean_text(text: str) -> str:
    """Remove non-printable characters (except whitespace)."""
    if not text:
        return ""
    return "".join(ch for ch in text if ch.isprintable() or ch in "\n\r\t")


def _chunk_text(markdown: str) -> list[str]:
    """Split markdown into cleaned chunks."""
    cleaned = markdown.encode("utf-8", "ignore").decode("utf-8")
    splitter = RecursiveCharacterTextSplitter(
        chunk_size=CHUNK_SIZE, chunk_overlap=CHUNK_OVERLAP
    )
    parts = splitter.split_documents([Document(page_content=cleaned)])
    return [_clean_text(p.page_content) for p in parts if _clean_text(p.page_content).strip()]


def _compute_embeddings(texts: list[str]) -> list[list[float]]:
    """Compute embeddings in batches."""
    model = _get_embedding_model()
    embeddings: list[list[float]] = []
    for i in range(0, len(texts), EMBEDDING_BATCH_SIZE):
        batch = texts[i : i + EMBEDDING_BATCH_SIZE]
        embeddings.extend(model.embed_documents(batch))
    return embeddings


def wait_for_weaviate() -> weaviate.WeaviateClient:
    """Wait for Weaviate to become ready, then return a connected client."""
    deadline = time.time() + WEAVIATE_TIMEOUT
    while True:
        try:
            client = weaviate.connect_to_custom(
                http_host=WEAVIATE_HOST,
                http_port=WEAVIATE_HTTP_PORT,
                http_secure=False,
                grpc_host=WEAVIATE_HOST,
                grpc_port=WEAVIATE_GRPC_PORT,
                grpc_secure=False,
                skip_init_checks=True,
            )
            if client.is_ready():
                log.info("Weaviate is ready")
                return client
            client.close()
        except Exception as e:
            if time.time() > deadline:
                raise TimeoutError(
                    f"Weaviate not ready after {WEAVIATE_TIMEOUT}s"
                ) from e
            log.info("Waiting for Weaviate (%s)...", e)
        time.sleep(WEAVIATE_RETRY_INTERVAL)


SYNC_HASH_COLLECTION = "SyncMetadata"


def _record_class(generated_dir: Path, file_stem: str, json_path: Path) -> None:
    """Note in generated/manifest.json which semanticId a class file was generated for, so that
    the server binds the class to that id only (the index may list other versions)."""
    manifest_path = generated_dir / "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        manifest = {}
    metadata = extract_metadata(json_path) or {}
    manifest[file_stem] = metadata.get("semanticId", "")
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")


def _syntax_error(content: str) -> str | None:
    """Return a short description if ``content`` is not valid Python, else None.

    aas-submodel-to-py can write modules that do not parse (for example an
    unescaped line break in a template description). The server cannot import
    such a module, so the template would silently lose its conformance check.
    """
    # compile, not ast.parse: duplicate arguments and similar errors only show up
    # at compile time.
    try:
        compile(content, "<generated>", "exec")
    except SyntaxError as exc:
        return f"line {exc.lineno}: {exc.msg}"
    return None


def generate_classes(templates: list[dict]) -> int:
    """Generate typed Python classes from IDTA submodel templates.

    Uses aas-submodel-to-py to produce one .py file per template from its
    V3.0 AAS JSON.  Files land in TEMPLATES_OUTPUT_DIR/generated/ and are
    loaded at runtime by the MCP server's template_validator module.

    Some published IDTA templates set id_short on SubmodelElementList items,
    violating AASd-120.  The generator uses failsafe=True internally, so it
    skips non-parseable elements and produces a partial class.  We suppress
    the SDK's per-element ERROR logs during generation (they are expected noise
    for non-conformant templates) and emit a single WARNING per affected file.

    Returns the number of successfully generated files.
    """
    if not GENERATE_TEMPLATE_CLASSES:
        log.info("GENERATE_TEMPLATE_CLASSES=false — skipping class generation")
        return 0

    import logging as _logging
    from aas_submodel_to_py.generator import SubmodelCodegen

    generated_dir = TEMPLATES_OUTPUT_DIR / "generated"
    generated_dir.mkdir(parents=True, exist_ok=True)

    # Write an __init__.py so the directory is importable as a package.
    (generated_dir / "__init__.py").write_text("", encoding="utf-8")

    codegen = SubmodelCodegen()
    count = 0

    # Silence the basyx deserialization logger during generation: its ERROR
    # lines for AASd-120 / AASd-131 violations in template JSON are expected
    # and handled gracefully by the generator's failsafe mode.  We restore the
    # level afterwards so normal operation is unaffected.
    basyx_deser_log = _logging.getLogger("basyx.aas.adapter.json.json_deserialization")
    _saved_level = basyx_deser_log.level
    basyx_deser_log.setLevel(_logging.CRITICAL)

    try:
        for tpl in templates:
            name = tpl["name"]
            template_dir = tpl["path"]

            json_path = find_json_v3_0(template_dir)
            if json_path is None:
                log.debug("No V3.0 JSON found for %s — skipping class generation", name)
                continue

            safe_name = re.sub(r'[<>:"/\\|?*]', "_", name)
            out_path = generated_dir / f"{safe_name}.py"

            try:
                codegen.generate_from(json_path, out_path)

                # A generated file with only the import block and no class body
                # means the parser found no usable Submodel (all elements
                # failed AASd-120).  Treat as a partial/empty result.
                content = out_path.read_text(encoding="utf-8") if out_path.exists() else ""
                if "class " not in content:
                    log.warning(
                        "No class generated for %s — template JSON may have "
                        "AASd-120 violations throughout; falling back to "
                        "metamodel-only validation for this template.",
                        name,
                    )
                    out_path.unlink(missing_ok=True)
                    continue

                error = _syntax_error(content)
                if error is not None:
                    log.warning(
                        "Generated class for %s is not valid Python (%s) — dropped; "
                        "falling back to metamodel-only validation for this template.",
                        name,
                        error,
                    )
                    out_path.unlink(missing_ok=True)
                    continue

                count += 1
                _record_class(generated_dir, safe_name, json_path)
                log.info("Generated class for %s → %s", name, out_path.name)

            except Exception as exc:
                # Non-fatal: templates without a parseable V3.0 JSON simply
                # have no generated class; metamodel-only validation applies.
                log.warning("Class generation failed for %s: %s", name, exc)
                out_path.unlink(missing_ok=True)
    finally:
        basyx_deser_log.setLevel(_saved_level)

    log.info("Class generation complete: %d / %d templates", count, len(templates))
    return count


def is_up_to_date(client: weaviate.WeaviateClient, repo_hash: str) -> bool:
    """Check if both the Weaviate collection and generated classes are current.

    Returns False if the generated/ directory is absent or empty, so a fresh
    stack start always produces classes even when the repo hash is unchanged.
    """
    if not client.collections.exists(SYNC_HASH_COLLECTION):
        return False
    if not client.collections.exists(_idta_collection()):
        return False

    # Regenerate classes if the output directory is missing or empty.
    generated_dir = TEMPLATES_OUTPUT_DIR / "generated"
    if GENERATE_TEMPLATE_CLASSES and (
        not generated_dir.exists() or not any(generated_dir.glob("*.py"))
    ):
        return False

    collection = client.collections.get(SYNC_HASH_COLLECTION)
    result = collection.query.fetch_objects(
        filters=wvq.Filter.by_property("key").equal("idta_templates"),
        limit=1,
    )
    if not result.objects:
        return False

    stored_hash = result.objects[0].properties.get("hash", "")
    return stored_hash == repo_hash


def store_sync_hash(client: weaviate.WeaviateClient, repo_hash: str) -> None:
    """Store the repo hash after successful sync."""
    if not client.collections.exists(SYNC_HASH_COLLECTION):
        client.collections.create(
            name=SYNC_HASH_COLLECTION,
            properties=[
                wvc.Property(name="key", data_type=wvc.DataType.TEXT),
                wvc.Property(name="hash", data_type=wvc.DataType.TEXT),
            ],
        )

    collection = client.collections.get(SYNC_HASH_COLLECTION)

    # Delete old entry if exists
    old = collection.query.fetch_objects(
        filters=wvq.Filter.by_property("key").equal("idta_templates"),
        limit=1,
    )
    for obj in old.objects:
        collection.data.delete_by_id(obj.uuid)

    collection.data.insert({"key": "idta_templates", "hash": repo_hash})
    log.info("Stored sync hash %s", repo_hash)


def setup_collection(client: weaviate.WeaviateClient) -> None:
    """Drop and recreate the IDTA collection for the current embedding model."""
    name = _idta_collection()
    if client.collections.exists(name):
        log.info("Deleting existing collection %s", name)
        client.collections.delete(name)

    log.info("Creating collection %s", name)
    client.collections.create(
        name=name,
        vector_config=wvc.Configure.Vectors.self_provided(),
        properties=[
            wvc.Property(name="text", data_type=wvc.DataType.TEXT),
            wvc.Property(name="templateName", data_type=wvc.DataType.TEXT),
            wvc.Property(name="pdfSource", data_type=wvc.DataType.TEXT),
            wvc.Property(name="version", data_type=wvc.DataType.TEXT),
            wvc.Property(name="semanticId", data_type=wvc.DataType.TEXT),
        ],
    )


def ingest_pdfs(
    client: weaviate.WeaviateClient,
    templates: list[dict],
    index_entries: list[dict],
) -> None:
    """Convert template PDFs to chunks and insert into Weaviate."""
    collection = client.collections.get(_idta_collection())

    # Build lookup for semantic IDs
    semantic_ids = {(e["name"], e["version"]): e.get("semanticId", "") for e in index_entries}

    total_chunks = 0
    total_pdfs = 0

    for tpl in templates:
        name = tpl["name"]
        version = tpl["version"]
        template_dir = tpl["path"]
        semantic_id = semantic_ids.get((name, version), "")

        pdfs = _find_pdfs(template_dir)
        if not pdfs:
            log.info("No PDFs found for %s", name)
            continue

        for pdf_path in pdfs:
            try:
                markdown = _convert_pdf(pdf_path)
            except Exception as e:
                log.warning("Failed to convert %s: %s", pdf_path, e)
                continue

            chunks = _chunk_text(markdown)
            if not chunks:
                log.warning("No text extracted from %s", pdf_path)
                continue

            try:
                vectors = _compute_embeddings(chunks)
            except Exception as e:
                log.error("Failed to embed chunks from %s: %s", pdf_path, e)
                continue

            data_objects = [
                wcd.DataObject(
                    properties={
                        "text": text,
                        "templateName": name,
                        "pdfSource": pdf_path.name,
                        "version": version,
                        "semanticId": semantic_id,
                    },
                    vector=vec,
                )
                for text, vec in zip(chunks, vectors)
            ]
            collection.data.insert_many(data_objects)

            total_chunks += len(chunks)
            total_pdfs += 1
            log.info(
                "Ingested %d chunks from %s (%s)",
                len(chunks), pdf_path.name, name,
            )

    log.info("PDF ingestion complete: %d PDFs, %d total chunks", total_pdfs, total_chunks)


# ---------------------------------------------------------------------------
# ConceptDescription push to BaSyx CD-Repository
# ---------------------------------------------------------------------------


def _b64url(s: str) -> str:
    """Base64-URL encode an AAS identifier (no padding, per IDTA Part 2 REST spec)."""
    return base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")


def push_concept_descriptions(templates: list[dict]) -> None:
    """PUT every ConceptDescription from each template's AAS package JSON
    into the BaSyx ConceptDescription Repository.

    Idempotent: PUT-by-id replaces existing entries silently. Per-CD failures
    are logged and do not abort the loop. Templates without CDs are skipped
    quietly.
    """
    if not PUSH_CONCEPT_DESCRIPTIONS:
        log.info("TEMPLATES_PUSH_CONCEPT_DESCRIPTIONS=false: ConceptDescriptions not pushed")
        return
    pushed_total = 0
    failed_total = 0
    skipped_total = 0
    templates_with_cds = 0

    with httpx.Client(base_url=CD_REPO_URL, timeout=BASYX_TIMEOUT) as client:
        for tpl in templates:
            name = tpl["name"]
            template_dir = tpl["path"]

            json_path_for_cd = tpl.get("json_path")
            if json_path_for_cd is not None:
                json_path_for_cd = Path(json_path_for_cd)
            else:
                json_path_for_cd = find_json(template_dir)
            if json_path_for_cd is None:
                continue
            try:
                data = json.loads(json_path_for_cd.read_text(encoding="utf-8-sig"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue

            cds = data.get("conceptDescriptions") or []
            if not cds:
                continue

            templates_with_cds += 1
            pushed = 0
            failed = 0

            for cd in cds:
                cd_id = cd.get("id")
                if not cd_id:
                    skipped_total += 1
                    continue

                try:
                    r = client.put(
                        f"/concept-descriptions/{_b64url(cd_id)}",
                        json=cd,
                    )
                    if r.status_code == 404:
                        # CD not yet present — fall back to POST
                        r = client.post("/concept-descriptions", json=cd)
                    if r.status_code in (200, 201, 204, 409):
                        pushed += 1
                    else:
                        failed += 1
                        log.warning(
                            "PUT CD %s failed: %d %s",
                            cd_id, r.status_code, r.text[:200],
                        )
                except httpx.HTTPError as e:
                    failed += 1
                    log.warning("PUT CD %s exception: %s", cd_id, e)

            pushed_total += pushed
            failed_total += failed
            log.info(
                "Pushed %d/%d CDs for template %s",
                pushed, len(cds), name,
            )

    log.info(
        "CD push complete: %d templates carried CDs, %d pushed, %d failed, %d skipped (no id)",
        templates_with_cds, pushed_total, failed_total, skipped_total,
    )


# ---------------------------------------------------------------------------
# Custom templates (user-defined, outside the IDTA git repo)
# ---------------------------------------------------------------------------


def sync_custom_templates(
    client: weaviate.WeaviateClient,
    custom_dir: Path,
    idta_index_entries: list[dict],
) -> None:
    """Process user-defined templates through the same pipeline as IDTA.

    Discovers templates with ``kind == "Template"``, writes index + per-template
    JSON, generates typed classes, ingests PDFs (if any), pushes CDs, and
    rewrites the final merged index.json.
    """
    custom_templates = discover_custom_templates(custom_dir)
    if not custom_templates:
        return

    # 1. Extract metadata + element structures (custom processing to avoid
    #    overwriting index.json — the merged index is written at the end).
    custom_index_entries = process_json_templates(custom_templates, write_index=False)

    # 2. Generate typed Python classes
    generate_custom_classes(custom_templates)

    # 3. Ingest PDFs if Weaviate collection exists (may not if IDTA was skipped
    #     and this is a fresh run with only custom templates).
    if client.collections.exists(_idta_collection()):
        ingest_pdfs(client, custom_templates, custom_index_entries)
    else:
        log.info(
            "Collection %s does not exist — skipping custom PDF ingestion",
            _idta_collection(),
        )

    # 4. Push ConceptDescriptions
    push_concept_descriptions(custom_templates)

    # 5. Write merged index (IDTA + custom)
    # A custom template replaces every earlier entry with its semanticId (all IDTA versions
    # and family parts with that id, and its own entries from prior runs, so the index does
    # not grow on repeated starts); IDTA versions that share a semanticId stay apart.
    def key(e: dict) -> str:
        return e.get("semanticId") or f"__nosid__{e.get('idShort', '')}"

    custom_keys = {key(e) for e in custom_index_entries}
    merged = [e for e in idta_index_entries if key(e) not in custom_keys] + custom_index_entries
    index_path = TEMPLATES_OUTPUT_DIR / "index.json"
    index_path.write_text(json.dumps(merged, indent=2, ensure_ascii=False), encoding="utf-8")
    log.info("Wrote merged index.json with %d templates (%d IDTA, %d custom, %d deduped)",
             len(merged), len(idta_index_entries), len(custom_index_entries),
             len(idta_index_entries) + len(custom_index_entries) - len(merged))


def generate_custom_classes(templates: list[dict]) -> int:
    """Generate typed Python classes from custom template JSON files.

    Mirrors generate_classes() but operates on the ``json_path`` key provided
    by discover_custom_templates instead of directory-based look-up.
    """
    if not GENERATE_TEMPLATE_CLASSES:
        log.info("GENERATE_TEMPLATE_CLASSES=false — skipping custom class generation")
        return 0

    import logging as _logging
    from aas_submodel_to_py.generator import SubmodelCodegen

    generated_dir = TEMPLATES_OUTPUT_DIR / "generated"
    generated_dir.mkdir(parents=True, exist_ok=True)
    (generated_dir / "__init__.py").write_text("", encoding="utf-8")

    codegen = SubmodelCodegen()
    count = 0

    basyx_deser_log = _logging.getLogger("basyx.aas.adapter.json.json_deserialization")
    _saved_level = basyx_deser_log.level
    basyx_deser_log.setLevel(_logging.CRITICAL)

    try:
        for tpl in templates:
            name = tpl["name"]
            json_path: Path | None = tpl.get("json_path")
            if json_path is None:
                continue

            safe_name = re.sub(r'["<>:|\\*?/]', "_", name)
            out_path = generated_dir / f"{safe_name}.py"

            try:
                codegen.generate_from(json_path, out_path)
                content = out_path.read_text(encoding="utf-8") if out_path.exists() else ""
                if "class " not in content:
                    log.warning(
                        "No class generated for %s — template JSON may have "
                        "AASd-120 violations; falling back to metamodel-only "
                        "validation for this template.",
                        name,
                    )
                    out_path.unlink(missing_ok=True)
                    continue

                error = _syntax_error(content)
                if error is not None:
                    log.warning(
                        "Generated custom class for %s is not valid Python (%s) — dropped; "
                        "falling back to metamodel-only validation for this template.",
                        name,
                        error,
                    )
                    out_path.unlink(missing_ok=True)
                    continue

                count += 1
                _record_class(generated_dir, safe_name, Path(json_path))
                log.info("Generated custom class for %s → %s", name, out_path.name)

            except Exception as exc:
                log.warning("Class generation failed for %s: %s", name, exc)
                out_path.unlink(missing_ok=True)
    finally:
        basyx_deser_log.setLevel(_saved_level)

    log.info("Custom class generation complete: %d / %d templates", count, len(templates))
    return count


def main():
    log.info("Starting submodel-templates-sync")

    # 1. Clone repo (or use a pre-loaded local copy if TEMPLATES_LOCAL_PATH is set).
    # Set TEMPLATES_LOCAL_PATH to a bind-mounted git clone of admin-shell-io/submodel-templates
    # when the container host has no internet access to GitHub.
    local_path = os.environ.get("TEMPLATES_LOCAL_PATH", "").strip()
    if local_path:
        clone_dir = Path(local_path)
        do_cleanup = False
        log.info("Using pre-loaded templates from %s (skipping git clone)", clone_dir)
    else:
        clone_dir = Path(tempfile.mkdtemp(prefix="submodel-templates-"))
        do_cleanup = True

    try:
        if do_cleanup:
            clone_repo(clone_dir)
        repo_hash = get_repo_hash(clone_dir)
        # The CD switch is not part of the hash: turning it on alone would drop and re-embed
        # every PDF. The push runs with a full sync (#21 tracks a push of its own).
        sync_hash = f"{repo_hash}+{SYNC_FORMAT}"
        log.info("Repo HEAD: %s (sync hash %s)", repo_hash, sync_hash)

        # Custom templates directory (always scanned, independent of IDTA hash).
        custom_dir = Path("/data/user-templates")

        # 2. Idempotency check — skip IDTA sync if already current from same commit
        client = wait_for_weaviate()
        try:
            idta_templates = []
            idta_index_entries = []

            if is_up_to_date(client, sync_hash):
                log.info(
                    "Collection %s already up-to-date (hash %s), skipping IDTA sync",
                    _idta_collection(), repo_hash,
                )
                # Read existing index so custom templates can merge correctly.
                existing_index = TEMPLATES_OUTPUT_DIR / "index.json"
                if existing_index.exists():
                    idta_index_entries = json.loads(existing_index.read_text(encoding="utf-8"))
            else:
                # The published templates are in published/
                published_dir = clone_dir / "published"
                if not published_dir.is_dir():
                    # Try alternative locations
                    for candidate in ["Published", "submodel-templates", "."]:
                        alt = clone_dir / candidate
                        if alt.is_dir() and any(alt.iterdir()):
                            published_dir = alt
                            break

                # 3. Discover every published version of the IDTA templates
                idta_templates = discover_templates(published_dir)
                if not idta_templates:
                    log.error("No templates discovered in %s", published_dir)
                else:
                    # 4. Extract IDTA JSON metadata and element structures (every version)
                    idta_index_entries = process_json_templates(idta_templates)

                    # 5-7 use the newest version of each template only: classes of several
                    # versions would overwrite each other, older CDs would overwrite newer
                    # ones with the same id, and the PDFs of every version would multiply
                    # the embedding time.
                    newest = newest_per_template(idta_templates)

                    # 5. Generate typed Python classes from V3.0 IDTA JSONs
                    generate_classes(newest)

                    # 6. Ingest IDTA PDFs into Weaviate
                    setup_collection(client)
                    ingest_pdfs(client, newest, idta_index_entries)

                    # 7. Push template-defined ConceptDescriptions to BaSyx (switchable)
                    push_concept_descriptions(newest)

                    # 8. Store sync hash on success
                    store_sync_hash(client, sync_hash)

            # 9. Custom templates — ALWAYS run (independent of IDTA hash)
            sync_custom_templates(client, custom_dir, idta_index_entries)

        finally:
            client.close()

    finally:
        if do_cleanup:
            shutil.rmtree(clone_dir, ignore_errors=True)

    log.info("submodel-templates-sync complete")


if __name__ == "__main__":
    main()
