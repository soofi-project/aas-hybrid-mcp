"""Moving the document chunks into the "V2" collection.

A fake Weaviate client stands in for the real one; it keeps collections as
lists of objects and implements only what migrate.py calls.
"""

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

    def iterator(self):
        return iter(list(self.objects))

    def _insert_many(self, objs):
        if self.client.fail_after is not None and len(self.objects) + len(objs) > self.client.fail_after:
            raise ConnectionError("weaviate went away")
        for o in objs:
            self.objects.append(types.SimpleNamespace(uuid=o.uuid, properties=o.properties, vector=o.vector))
        return types.SimpleNamespace(has_errors=False, errors={})

    def _insert(self, props):
        self.objects.append(types.SimpleNamespace(uuid=uuid.uuid4(), properties=props, vector=None))

    def _fetch(self, filters=None, limit=None):
        return types.SimpleNamespace(objects=list(self.objects))


class FakeClient:
    def __init__(self):
        self.store = {}
        self.fail_after = None
        self.collections = types.SimpleNamespace(
            exists=lambda n: n in self.store,
            get=lambda n: FakeCollection(self, n),
            delete=lambda n: self.store.pop(n),
            create=lambda name, **kw: self.store.setdefault(name, []),
        )


def ensure(client, name):
    client.store.setdefault(name, [])


def embed(texts):
    return [[float(len(t))] for t in texts]


def chunk(text, **extra):
    props = {"text": text, "submodel_id": "urn:sm:1", "sm_element_path": "Docs.Manual", "source_page": 3, **extra}
    return types.SimpleNamespace(uuid=uuid.uuid4(), properties=props, vector=[0.5])


@pytest.fixture
def client():
    c = FakeClient()
    c.store[OLD] = [chunk("first chunk"), chunk("second"), chunk("third one", content_hash="h")]
    return c


def test_legacy_name_only_for_v2():
    assert migrate.legacy_name(NEW) == OLD
    assert migrate.legacy_name("Aas_documentsBgeM3") is None


def test_copies_every_chunk_with_properties_and_new_vectors(client):
    assert migrate.migrate(client, NEW, ensure, embed, batch_size=2) == 3
    old, new = client.store[OLD], client.store[NEW]
    assert [o.uuid for o in new] == [o.uuid for o in old]
    assert [o.properties for o in new] == [o.properties for o in old]
    assert [o.vector for o in new] == [[11.0], [6.0], [9.0]]
    assert len(old) == 3, "the old collection stays for a rollback"


def test_runs_once(client):
    migrate.migrate(client, NEW, ensure, embed, batch_size=10)
    client.store[NEW].pop()  # a document deleted later by an event
    assert migrate.migrate(client, NEW, ensure, embed, batch_size=10) == 0
    assert len(client.store[NEW]) == 2


def test_nothing_to_do_without_old_collection():
    c = FakeClient()
    assert migrate.migrate(c, NEW, ensure, embed, batch_size=10) == 0
    assert NEW not in c.store


def test_an_interrupted_run_starts_over(client):
    client.fail_after = 2
    with pytest.raises(ConnectionError):
        migrate.migrate(client, NEW, ensure, embed, batch_size=2)
    assert len(client.store[NEW]) == 2  # partial, no marker
    client.fail_after = None
    assert migrate.migrate(client, NEW, ensure, embed, batch_size=2) == 3
    assert len(client.store[NEW]) == 3


def test_retries_until_done(client):
    attempts = []

    def flaky_client():
        attempts.append(1)
        if len(attempts) < 3:
            raise ConnectionError("not up yet")
        return client

    copied = migrate.migrate_until_done(flaky_client, NEW, ensure, embed, 10, sleep=lambda s: None)
    assert copied == 3 and len(attempts) == 3
