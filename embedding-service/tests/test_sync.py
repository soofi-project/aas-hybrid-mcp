"""Created/Updated handling of the embedding service: the payload is the new
state of the event's scope, PDFs are looked for at the leaves, and chunks of
PDFs that vanished from the scope are removed.

``pdf`` and ``vectorstore`` are stubbed (docling and weaviate stay out of the
picture); ``_ingest_pdf`` is a spy unless the test is about the ingest itself.
"""

import importlib
import sys
import types

import pytest
import requests

SUBMODEL = "urn:submodel:mir100:001:eventdemo"


def pdf(id_short=None, **extra):
    el = {"modelType": "File", "contentType": "application/pdf", "value": "/m.pdf"}
    if id_short is not None:
        el["idShort"] = id_short
    el.update(extra)
    return el


def collection(id_short, *children):
    el = {"modelType": "SubmodelElementCollection", "value": list(children)}
    if id_short is not None:
        el["idShort"] = id_short
    return el


def element_list(id_short, *children):
    return {"modelType": "SubmodelElementList", "idShort": id_short, "value": list(children)}


def ref(path, content_hash="h"):
    return types.SimpleNamespace(uuid=f"uuid:{path}", sm_element_path=path, content_hash=content_hash)


def element_event(kind, element, path=None):
    event = {"type": f"SUBMODEL_{kind}", "id": SUBMODEL, "smElement": element}
    if path:
        event["smElementPath"] = path
    return event


def _in_scope(path, scope):
    if not scope:
        return True
    return path == scope or path.startswith((scope + ".", scope + "["))


@pytest.fixture
def env(monkeypatch):
    stored = []
    ingested = []
    deleted = []

    pdf_mod = types.ModuleType("pdf")
    pdf_mod.ChunkData = object
    for name in ("_strip_page_markers", "chunk_text", "compute_embeddings", "convert_pdf_to_markdown", "download_pdf"):
        setattr(pdf_mod, name, lambda *a, **k: None)

    store = types.ModuleType("vectorstore")
    store.list_chunk_refs = lambda submodel_id, scope=None: [
        r for r in stored if _in_scope(r.sm_element_path, scope)
    ]
    store.delete_chunks = lambda refs: deleted.extend(r.sm_element_path for r in refs)
    store.delete_documents = lambda *a, **k: None
    store.has_chunks = lambda *a, **k: False
    store.insert_chunks = lambda **k: None

    monkeypatch.setitem(sys.modules, "pdf", pdf_mod)
    monkeypatch.setitem(sys.modules, "vectorstore", store)
    monkeypatch.delitem(sys.modules, "handlers", raising=False)

    import handlers

    def spy(url, id_short, submodel_id, sm_element_path):
        ingested.append(sm_element_path)

    monkeypatch.setattr(handlers, "_ingest_pdf", spy)
    return types.SimpleNamespace(handlers=handlers, stored=stored, ingested=ingested, deleted=deleted)


def test_pdf_nested_in_lists_and_collections_is_found_under_a_container_event(env):
    deep = element_list(
        "Documents",
        collection(None, element_list("DocumentVersions", collection(None, element_list("DigitalFiles", pdf())))),
    )
    env.handlers.handle_update(element_event("UPDATED", deep, "Documents"))
    assert env.ingested == ["Documents[0].DocumentVersions[0].DigitalFiles[0]"]


def test_container_event_ingests_nested_file_under_its_full_path(env):
    env.handlers.handle_update(element_event("UPDATED", collection("Docs", pdf("Manual")), "Docs"))
    assert env.ingested == ["Docs.Manual"]


def test_element_path_is_not_doubled_for_a_file_event(env):
    env.handlers.handle_create(element_event("CREATED", pdf("Manual"), "Docs.Manual"))
    assert env.ingested == ["Docs.Manual"]


def test_element_event_without_path_falls_back_to_the_idshort(env):
    env.handlers.handle_create(element_event("CREATED", pdf("Manual")))
    assert env.ingested == ["Manual"]


def test_submodel_event_walks_all_roots(env):
    sm = {"modelType": "Submodel", "id": SUBMODEL, "submodelElements": [pdf("Manual"), collection("Docs", pdf("Manual"))]}
    env.handlers.handle_create({"type": "SUBMODEL_CREATED", "id": SUBMODEL, "submodel": sm})
    assert env.ingested == ["Manual", "Docs.Manual"]


def test_update_removes_chunks_of_a_pdf_that_left_the_scope(env):
    env.stored += [ref("Docs.Manual"), ref("Docs.Old"), ref("Other.Manual"), ref("Manual")]
    env.handlers.handle_update(element_event("UPDATED", collection("Docs", pdf("Manual")), "Docs"))
    assert env.deleted == ["Docs.Old"]
    assert env.ingested == ["Docs.Manual"]


def test_emptied_container_removes_everything_below_it_and_nothing_else(env):
    env.stored += [ref("Docs.Manual"), ref("Docs.Sub.Manual"), ref("Docs2.Manual"), ref("Manual")]
    env.handlers.handle_update(element_event("UPDATED", collection("Docs"), "Docs"))
    assert sorted(env.deleted) == ["Docs.Manual", "Docs.Sub.Manual"]
    assert env.ingested == []


def test_top_level_manual_leaves_docs_manual_alone(env):
    env.stored += [ref("Manual"), ref("Docs.Manual")]
    env.handlers.handle_update(element_event("UPDATED", pdf("Manual"), "Manual"))
    assert env.deleted == []


def test_submodel_update_drops_only_vanished_pdfs_and_keeps_the_rest(env):
    env.stored += [ref("Manual"), ref("Gone"), ref("Docs.Manual")]
    sm = {"modelType": "Submodel", "id": SUBMODEL, "submodelElements": [pdf("Manual"), collection("Docs", pdf("Manual"))]}
    env.handlers.handle_update({"type": "SUBMODEL_UPDATED", "id": SUBMODEL, "submodel": sm})
    assert env.deleted == ["Gone"]
    assert env.ingested == ["Manual", "Docs.Manual"]


def test_transient_error_below_a_container_propagates(env, monkeypatch):
    def boom(**kwargs):
        raise ConnectionError("embedding endpoint down")

    monkeypatch.setattr(env.handlers, "_ingest_pdf", boom)
    with pytest.raises(ConnectionError):
        env.handlers.handle_update(element_event("UPDATED", collection("Docs", pdf("Manual")), "Docs"))


def test_missing_attachment_below_a_container_is_skipped_and_siblings_continue(env, monkeypatch):
    seen = []

    def ingest(url, id_short, submodel_id, sm_element_path):
        seen.append(sm_element_path)
        if sm_element_path == "Docs.A":
            raise env.handlers.AttachmentNotFound("404")

    monkeypatch.setattr(env.handlers, "_ingest_pdf", ingest)
    env.handlers.handle_update(element_event("UPDATED", collection("Docs", pdf("A"), pdf("B")), "Docs"))
    assert seen == ["Docs.A", "Docs.B"]


def test_missing_attachment_on_the_addressed_file_still_raises(env, monkeypatch):
    def ingest(**kwargs):
        raise env.handlers.AttachmentNotFound("404")

    monkeypatch.setattr(env.handlers, "_ingest_pdf", ingest)
    with pytest.raises(env.handlers.AttachmentNotFound):
        env.handlers.handle_create(element_event("CREATED", pdf("Manual"), "Manual"))


def test_broken_pdf_below_a_container_is_skipped_but_raises_for_the_addressed_file(env, monkeypatch):
    seen = []

    def ingest(url, id_short, submodel_id, sm_element_path):
        seen.append(sm_element_path)
        if sm_element_path.endswith(".A"):
            raise env.handlers.PermanentProcessingError("corrupt")

    monkeypatch.setattr(env.handlers, "_ingest_pdf", ingest)
    env.handlers.handle_update(element_event("UPDATED", collection("Docs", pdf("A"), pdf("B")), "Docs"))
    assert seen == ["Docs.A", "Docs.B"]
    with pytest.raises(env.handlers.PermanentProcessingError):
        env.handlers.handle_update(element_event("UPDATED", pdf("A"), "Docs.A"))


def test_http_404_on_download_becomes_attachment_not_found(env, monkeypatch):
    # the real _ingest_pdf, not the spy
    handlers = importlib.reload(env.handlers)
    response = requests.Response()
    response.status_code = 404

    def download(url):
        raise requests.HTTPError(response=response)

    monkeypatch.setattr(handlers, "download_pdf", download)
    with pytest.raises(handlers.AttachmentNotFound):
        handlers._ingest_pdf("/m.pdf", "Manual", SUBMODEL, "Docs.Manual")


def test_unchanged_content_is_not_converted_again(env, monkeypatch):
    handlers = importlib.reload(env.handlers)
    calls = []
    monkeypatch.setattr(handlers, "download_pdf", lambda url: b"%PDF")
    monkeypatch.setattr(handlers, "has_chunks", lambda *a: True)
    monkeypatch.setattr(handlers, "convert_pdf_to_markdown", lambda b: calls.append("convert"))
    handlers._ingest_pdf("/m.pdf", "Manual", SUBMODEL, "Docs.Manual")
    assert calls == []


def test_element_event_without_path_and_idshort_deletes_nothing(env):
    env.stored += [ref("Manual"), ref("Docs.Manual")]
    env.handlers.handle_update({"type": "SUBMODEL_UPDATED", "id": SUBMODEL, "smElement": {}})
    assert env.deleted == []
    assert env.ingested == []


def test_submodel_event_without_an_element_list_deletes_nothing(env):
    env.stored += [ref("Manual")]
    env.handlers.handle_update({"type": "SUBMODEL_UPDATED", "id": SUBMODEL, "submodel": {"modelType": "Submodel", "id": SUBMODEL}})
    assert env.deleted == []


def test_submodel_event_with_an_empty_element_list_removes_all(env):
    env.stored += [ref("Manual"), ref("Docs.Manual")]
    env.handlers.handle_update(
        {"type": "SUBMODEL_UPDATED", "id": SUBMODEL, "submodel": {"modelType": "Submodel", "id": SUBMODEL, "submodelElements": []}}
    )
    assert sorted(env.deleted) == ["Docs.Manual", "Manual"]


def test_one_transient_failure_does_not_stop_the_siblings_but_fails_the_event(env, monkeypatch):
    seen = []

    def ingest(url, id_short, submodel_id, sm_element_path):
        seen.append(sm_element_path)
        if sm_element_path == "Docs.A":
            raise ConnectionError("dead host")

    monkeypatch.setattr(env.handlers, "_ingest_pdf", ingest)
    with pytest.raises(ConnectionError):
        env.handlers.handle_update(element_event("UPDATED", collection("Docs", pdf("A"), pdf("B")), "Docs"))
    assert seen == ["Docs.A", "Docs.B"]


@pytest.mark.parametrize("status,permanent", [(401, True), (403, True), (400, True), (408, False), (429, False), (500, False), (503, False)])
def test_download_status_decides_between_permanent_and_transient(env, monkeypatch, status, permanent):
    handlers = importlib.reload(env.handlers)
    response = requests.Response()
    response.status_code = status

    def download(url):
        raise requests.HTTPError(response=response)

    monkeypatch.setattr(handlers, "download_pdf", download)
    expected = handlers.PermanentProcessingError if permanent else requests.HTTPError
    with pytest.raises(expected) as info:
        handlers._ingest_pdf("http://ext/m.pdf", "Manual", SUBMODEL, "Manual")
    assert isinstance(info.value, handlers.PermanentProcessingError) is permanent


@pytest.mark.parametrize(
    "blanked",
    [
        pdf("Manual", contentType=" ", value=" "),  # what BaSyx sends after DELETE .../attachment
        pdf("Manual", value=""),
        pdf("Manual", value=None),
    ],
)
def test_removed_attachment_removes_its_chunks_below_a_container(env, blanked):
    env.stored += [ref("Docs.Manual"), ref("Other.Manual")]
    env.handlers.handle_update(element_event("UPDATED", collection("Docs", blanked), "Docs"))
    assert env.deleted == ["Docs.Manual"]
    assert env.ingested == []


def test_removed_attachment_removes_its_chunks_for_a_top_level_file(env):
    env.stored += [ref("Manual"), ref("Docs.Manual")]
    env.handlers.handle_update(element_event("UPDATED", pdf("Manual", contentType=" ", value=" "), "Manual"))
    assert env.deleted == ["Manual"]


def test_missing_attachment_keeps_existing_chunks_and_warns(env, monkeypatch, caplog):
    env.stored += [ref("Docs.Manual")]

    def ingest(**kwargs):
        raise env.handlers.AttachmentNotFound("404")

    monkeypatch.setattr(env.handlers, "_ingest_pdf", ingest)
    with caplog.at_level("INFO"):
        env.handlers.handle_update(element_event("UPDATED", collection("Docs", pdf("Manual")), "Docs"))
    assert env.deleted == []
    assert [r.levelname for r in caplog.records if "Docs.Manual" in r.getMessage()] == ["WARNING"]


def test_first_missing_attachment_is_only_an_info(env, monkeypatch, caplog):
    def ingest(**kwargs):
        raise env.handlers.AttachmentNotFound("404")

    monkeypatch.setattr(env.handlers, "_ingest_pdf", ingest)
    with caplog.at_level("INFO"):
        env.handlers.handle_update(element_event("UPDATED", collection("Docs", pdf("Manual")), "Docs"))
    assert [r.levelname for r in caplog.records if "Docs.Manual" in r.getMessage()] == ["INFO"]


def test_404_on_an_external_url_is_an_ordinary_permanent_error(env, monkeypatch):
    handlers = importlib.reload(env.handlers)
    response = requests.Response()
    response.status_code = 404

    def download(url):
        raise requests.HTTPError(response=response)

    monkeypatch.setattr(handlers, "download_pdf", download)
    with pytest.raises(handlers.PermanentProcessingError) as info:
        handlers._ingest_pdf("http://ext/m.pdf", "Manual", SUBMODEL, "Manual")
    assert not isinstance(info.value, handlers.AttachmentNotFound)
