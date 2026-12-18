"""Route contract of POST /events — the part that decides whether the
connector task survives.

Needs flask, so it skips outside the service image. ``config`` and ``handlers``
are stubbed to keep weaviate and docling out of the picture; the handlers are
spies, because the interesting question here is *which* handler is called with
*what* and which HTTP status comes back — not what the ingest itself does.
"""

import sys
import threading
import types

import pytest

pytest.importorskip("flask")

SUBMODEL = "urn:submodel:mir100:001:eventdemo"


def make_handler(calls, name, exc=None):
    def handler(event):
        calls.append((name, event))
        if exc is not None:
            raise exc

    return handler


@pytest.fixture
def service(monkeypatch):
    calls = []

    class PermanentProcessingError(Exception):
        pass

    handlers = types.ModuleType("handlers")
    handlers.PermanentProcessingError = PermanentProcessingError
    handlers.handle_create = make_handler(calls, "create")
    handlers.handle_update = make_handler(calls, "update")
    handlers.handle_delete = make_handler(calls, "delete")

    config = types.ModuleType("config")
    config.ON_PROCESSING_ERROR = "skip"

    migrate = types.ModuleType("migrate")
    migrate.start_migration = lambda lock: None  # no pre-fix collection

    monkeypatch.setitem(sys.modules, "handlers", handlers)
    monkeypatch.setitem(sys.modules, "migrate", migrate)
    monkeypatch.setitem(sys.modules, "config", config)
    monkeypatch.delitem(sys.modules, "app", raising=False)

    import app as app_module

    assert app_module.ON_PROCESSING_ERROR == "skip"
    return types.SimpleNamespace(
        client=app_module.app.test_client(), calls=calls, module=app_module
    )


def adapter_body(change="Created", model_type="Submodel", keys=None):
    return {
        "sourceSemanticId": f"https://fai2.cos.dfki.de/aas/ChangeType/{change}",
        "observableReference": {
            "type": "ModelReference",
            "keys": keys or [{"type": "Submodel", "value": SUBMODEL}],
        },
        "payload": {"modelType": model_type, "id": SUBMODEL, "idShort": "Demo"},
    }


def test_created_submodel_reaches_create_handler(service):
    resp = service.client.post("/events", json=adapter_body())
    assert resp.status_code == 200
    assert resp.get_json()["status"] == "success"
    name, event = service.calls[0]
    assert name == "create"
    assert event["type"] == "SUBMODEL_CREATED"
    assert event["submodel"]["modelType"] == "Submodel"


def test_element_update_reaches_update_handler_with_path(service):
    keys = [
        {"type": "Submodel", "value": SUBMODEL},
        {"type": "SubmodelElement", "value": "Documents"},
    ]
    resp = service.client.post(
        "/events", json=adapter_body("Updated", "SubmodelElementList", keys)
    )
    assert resp.status_code == 200
    name, event = service.calls[0]
    assert name == "update"
    assert event["smElementPath"] == "Documents"


def test_delete_reaches_delete_handler(service):
    resp = service.client.post("/events", json=adapter_body("Deleted", "File"))
    assert resp.status_code == 200
    assert service.calls[0][0] == "delete"


def test_payloadless_delete_reaches_delete_handler_with_id_and_path(service):
    keys = [
        {"type": "Submodel", "value": SUBMODEL},
        {"type": "SubmodelElement", "value": "Manual"},
    ]
    body = adapter_body("Deleted", keys=keys)
    del body["payload"]
    resp = service.client.post("/events", json=body)
    assert resp.status_code == 200
    assert resp.get_json()["status"] == "success"
    name, event = service.calls[0]
    assert name == "delete"
    assert event["id"] == SUBMODEL
    assert event["smElementPath"] == "Manual"


def test_native_shape_still_works(service):
    body = {"type": "SM_ELEMENT_CREATED", "id": "urn:aas:mir100:001:x", "submodel": {}}
    resp = service.client.post("/events", json=body)
    assert resp.status_code == 200
    assert service.calls[0] == ("create", body)


def test_aas_event_is_acked_with_200_and_no_handler(service):
    """The regression that broke the pipeline: a 4xx here kills the task."""
    body = adapter_body(
        "Created",
        "AssetAdministrationShell",
        [{"type": "AssetAdministrationShell", "value": "urn:aas:mir100:001"}],
    )
    resp = service.client.post("/events", json=body)
    assert resp.status_code == 200
    assert resp.get_json()["status"] == "ignored"
    assert service.calls == []


def test_unknown_event_type_is_acked_with_200(service):
    resp = service.client.post("/events", json=adapter_body("Announced"))
    assert resp.status_code == 200
    assert resp.get_json()["status"] == "ignored"
    assert service.calls == []


def test_non_object_body_is_a_400(service):
    resp = service.client.post("/events", json=["nope"])
    assert resp.status_code == 400
    assert service.calls == []


def test_permanent_error_is_skipped_with_200(service):
    # app.py binds the handlers with `from handlers import ...`, so they have
    # to be replaced in the app module, not in the stub module.
    service.module.handle_create = make_handler(
        service.calls, "create", service.module.PermanentProcessingError("no text")
    )
    resp = service.client.post("/events", json=adapter_body())
    assert resp.status_code == 200
    assert resp.get_json()["status"] == "skipped"


def test_transient_error_is_500_so_kafka_retries(service):
    service.module.handle_create = make_handler(
        service.calls, "create", RuntimeError("weaviate down")
    )
    resp = service.client.post("/events", json=adapter_body())
    assert resp.status_code == 500


def test_health_answers_while_an_event_is_processed_and_events_run_one_at_a_time(service):
    entered, release = threading.Event(), threading.Event()
    running, overlap = [], []

    def slow_create(event):
        running.append(1)
        overlap.append(len(running))
        entered.set()
        release.wait(5)
        running.pop()

    service.module.handle_create = slow_create
    results = []
    posts = [
        threading.Thread(target=lambda: results.append(service.client.post("/events", json=adapter_body()).status_code))
        for _ in range(2)
    ]
    posts[0].start()
    assert entered.wait(5)
    posts[1].start()

    assert service.client.get("/health").status_code == 200  # the first event is still running

    release.set()
    for p in posts:
        p.join(5)
    assert results == [200, 200]
    assert max(overlap) == 1
