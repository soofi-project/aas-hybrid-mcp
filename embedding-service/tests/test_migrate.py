"""Moving the document chunks into the "V2" collection.

A fake Weaviate client stands in for the real one; it keeps collections as
lists of objects and implements only what migrate.py calls. Filters are not
evaluated (the fake returns every object), which also checks that migrate.py
compares exactly instead of trusting Weaviate's token match.
"""

import threading
import types
import uuid

import pytest

pytest.importorskip("weaviate")

import migrate  # noqa: E402

OLD = "Aas_documentsQwen3Embedding8B"
NEW = OLD + "V2"


class FakeCollection:
    def __init__(self, client, name):
        self.client, self.name = client, name
        self.data = types.SimpleNamespace(insert_many=self._insert_many, insert=self._insert)
        self.query = types.SimpleNamespace(fetch_objects=self._fetch)

    @property
    def objects(self):
        return self.client.store[self.name]

    def iterator(self, **kwargs):
        return iter(list(self.objects))

    def _insert_many(self, objs):
        self.client.inserts += 1
        if self.client.fail_on and self.client.fail_on(objs):
            raise ConnectionError("endpoint went away")
        for o in objs:
            # Weaviate batch import replaces an object with the same UUID.
            self.objects[:] = [x for x in self.objects if x.uuid != o.uuid]
            self.objects.append(types.SimpleNamespace(uuid=o.uuid, properties=o.properties, vector=o.vector))
        return types.SimpleNamespace(has_errors=False, errors={})

    def _insert(self, props):
        self.objects.append(types.SimpleNamespace(uuid=uuid.uuid4(), properties=props, vector=None))

    def _fetch(self, filters=None, limit=None):
        return types.SimpleNamespace(objects=list(self.objects))


class FakeClient:
    def __init__(self):
        self.store = {}
        self.inserts = 0
        self.fail_on = None
        self.collections = types.SimpleNamespace(
            exists=lambda n: n in self.store,
            get=lambda n: FakeCollection(self, n),
            create=lambda name, **kw: self.store.setdefault(name, []),
        )


def ensure(client, name):
    client.store.setdefault(name, [])


def embed(texts):
    assert all(t.strip() for t in texts), "no empty text is sent"
    return [[float(len(t))] for t in texts]


def chunk(text, sm="urn:sm:1", path="Docs.Manual"):
    props = {"text": text, "submodel_id": sm, "sm_element_path": path, "source_page": 3, "content_hash": "h"}
    return types.SimpleNamespace(uuid=uuid.uuid4(), properties=props, vector=[0.5])


@pytest.fixture
def client():
    c = FakeClient()
    c.store[OLD] = [
        chunk("first chunk"), chunk("second"),
        chunk("other submodel", sm="urn:sm:1:v2"),  # token-matches urn:sm:1 in Weaviate
        chunk("   "),
    ]
    return c


def make(client, **kw):
    return migrate.Migration(lambda: client, OLD, NEW, ensure, embed, 2, threading.Lock(), sleep=lambda s: None, **kw)


def new_texts(client):
    return sorted(o.properties["text"] for o in client.store[NEW])


def test_legacy_name_only_for_v2():
    assert migrate.legacy_name(NEW) == OLD
    assert migrate.legacy_name("Aas_documentsBgeM3") is None


def test_copies_every_chunk_with_properties_and_new_vectors(client):
    make(client).run()
    old = {o.uuid: o for o in client.store[OLD]}
    new = client.store[NEW]
    assert new_texts(client) == ["first chunk", "other submodel", "second"]
    for o in new:
        assert o.properties == old[o.uuid].properties
        assert o.vector == [float(len(o.properties["text"]))]
    assert len(client.store[OLD]) == 4, "the old collection stays for a rollback"


def test_runs_once_across_restarts(client):
    make(client).run()
    client.store[NEW].pop()  # a chunk deleted later by an event
    m = make(client)
    m.run()
    assert len(client.store[NEW]) == 2 and not m.active


def test_an_event_copies_its_submodel_first_and_is_never_overwritten(client):
    m = make(client)
    m.touch("urn:sm:1")
    assert new_texts(client) == ["first chunk", "second"]
    # The event now deletes the submodel's chunks; the background copy must not bring them back.
    client.store[NEW][:] = [o for o in client.store[NEW] if o.properties["submodel_id"] != "urn:sm:1"]
    m.run()
    assert new_texts(client) == ["other submodel"]


def test_a_restart_never_copies_a_recorded_submodel_again(client):
    make(client).touch("urn:sm:1")
    client.store[NEW].clear()  # an event deleted it in the earlier process
    m = make(client)
    m.touch("urn:sm:1")
    assert client.store[NEW] == []


def test_an_interrupted_run_resumes_without_duplicates(client):
    client.fail_on = lambda objs: any(o.properties["submodel_id"] == "urn:sm:1:v2" for o in objs)
    m = make(client)
    with pytest.raises(ConnectionError):
        m.run_once()
    assert new_texts(client) == ["first chunk", "second"]
    client.fail_on = None
    m.run()
    assert new_texts(client) == ["first chunk", "other submodel", "second"]


def test_a_submodel_that_keeps_failing_is_skipped(client):
    client.fail_on = lambda objs: any(o.properties["submodel_id"] == "urn:sm:1" for o in objs)
    m = make(client)
    m.run()
    assert new_texts(client) == ["other submodel"] and not m.active


def test_nothing_to_do_without_old_collection():
    c = FakeClient()
    m = make(c)
    m.run()
    m.touch("urn:sm:1")
    assert NEW not in c.store and not m.active


def test_retries_until_done(client):
    attempts = []
    real = client

    def flaky():
        attempts.append(1)
        if len(attempts) < 3:
            raise ConnectionError("not up yet")
        return real

    m = migrate.Migration(flaky, OLD, NEW, ensure, embed, 2, threading.Lock(), sleep=lambda s: None)
    m.run()
    assert len(attempts) == 3 and not m.active


def test_only_the_openai_provider_migrates(monkeypatch):
    monkeypatch.setenv("EMBEDDING_MODEL", "ollama:some-embed-v2")
    assert migrate.start_migration(threading.Lock()) is None


def test_a_failed_load_leaves_the_records_unloaded(client):
    make(client).touch("urn:sm:1")
    client.store[NEW].clear()  # deleted by an event in the earlier process
    m = make(client)
    real_get = client.collections.get

    def broken(name):
        if name == migrate.STATE_COLLECTION:
            raise ConnectionError("weaviate down")
        return real_get(name)

    client.collections.get = broken
    with pytest.raises(ConnectionError):
        m.touch("urn:sm:1")
    assert not m.loaded
    client.collections.get = real_get
    m.touch("urn:sm:1")
    assert client.store[NEW] == []
