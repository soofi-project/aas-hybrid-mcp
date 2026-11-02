"""Exact matching of stored chunks.

``submodel_id`` and ``sm_element_path`` are word-tokenized TEXT properties in
Weaviate, so a filter ``equal`` is a token-set match: ``urn:sm:1`` also finds
``urn:sm:1:v2`` and ``Manual`` finds ``Docs.Manual``. These tests pin that the
service compares exactly instead.
"""

import types
import uuid

import pytest

pytest.importorskip("weaviate")

import vectorstore  # noqa: E402

SM = "urn:sm:1"


def obj(uuid, submodel_id, path, content_hash="h"):
    return types.SimpleNamespace(
        uuid=uuid,
        properties={"submodel_id": submodel_id, "sm_element_path": path, "content_hash": content_hash},
    )


@pytest.fixture
def fake(monkeypatch):
    objects = []

    class Collection:
        query = types.SimpleNamespace(
            fetch_objects=lambda **kw: types.SimpleNamespace(objects=list(objects))
        )

    client = types.SimpleNamespace(
        collections=types.SimpleNamespace(exists=lambda name: True, get=lambda name: Collection())
    )
    monkeypatch.setattr(vectorstore, "_get_client", lambda: client)
    monkeypatch.setattr(vectorstore, "_get_collection_name", lambda base: base)
    return objects


@pytest.mark.parametrize(
    "path,scope,expected",
    [
        ("Docs", "Docs", True),
        ("Docs.Manual", "Docs", True),
        ("Docs.Sub.Manual", "Docs", True),
        ("Documents[0].File", "Documents", True),
        ("Docs2.Manual", "Docs", False),
        ("Documents2[0]", "Documents", False),
        ("Docs.Manual", "Manual", False),
        ("Docs.Manual", "Docs.Man", False),
        ("Manual", "Docs.Manual", False),
        ("anything", None, True),
        ("anything", "", False),
    ],
)
def test_path_in_scope(path, scope, expected):
    assert vectorstore.path_in_scope(path, scope) is expected


def test_refs_of_another_submodel_with_overlapping_tokens_are_dropped(fake):
    fake += [obj("a", SM, "Manual"), obj("b", SM + ":v2", "Manual")]
    assert [r.uuid for r in vectorstore.list_chunk_refs(SM)] == ["a"]


def test_delete_documents_deletes_only_the_subtree_by_uuid(fake, monkeypatch):
    fake += [
        obj("1", SM, "Docs.Manual"),
        obj("2", SM, "Docs.Sub.Manual"),
        obj("3", SM, "Manual"),
        obj("4", SM, "Docs2.Manual"),
        obj("5", SM + ":v2", "Docs.Manual"),
    ]
    deleted = []
    monkeypatch.setattr(vectorstore, "delete_chunks", lambda refs: deleted.extend(r.uuid for r in refs))
    vectorstore.delete_documents(SM, "Docs")
    assert sorted(deleted) == ["1", "2"]


def test_delete_documents_without_path_takes_the_whole_submodel_but_not_its_neighbour(fake, monkeypatch):
    fake += [obj("1", SM, "A"), obj("2", SM, "B.C"), obj("3", SM + ":v2", "A")]
    deleted = []
    monkeypatch.setattr(vectorstore, "delete_chunks", lambda refs: deleted.extend(r.uuid for r in refs))
    vectorstore.delete_documents(SM)
    assert sorted(deleted) == ["1", "2"]


def test_has_chunks_does_not_confuse_a_nested_path_with_a_top_level_one(fake):
    fake += [obj("1", SM, "Docs.Manual", "H")]
    assert vectorstore.has_chunks(SM, "Docs.Manual", "H") is True
    assert vectorstore.has_chunks(SM, "Manual", "H") is False
    assert vectorstore.has_chunks(SM, "Docs.Manual", "other") is False


def test_delete_chunks_deletes_by_uuid_and_raises_on_a_partial_failure(fake, monkeypatch):
    calls = []

    def delete_many(where):
        calls.append(where)
        return types.SimpleNamespace(failed=1, successful=1)

    client = types.SimpleNamespace(
        collections=types.SimpleNamespace(
            get=lambda name: types.SimpleNamespace(data=types.SimpleNamespace(delete_many=delete_many))
        )
    )
    monkeypatch.setattr(vectorstore, "_get_client", lambda: client)
    refs = [vectorstore.ChunkRef(str(uuid.uuid4()), SM, "A", "h"), vectorstore.ChunkRef(str(uuid.uuid4()), SM, "B", "h")]
    with pytest.raises(RuntimeError, match="1 of 2"):
        vectorstore.delete_chunks(refs)
    assert len(calls) == 1


def test_delete_chunks_with_nothing_to_delete_does_not_touch_weaviate(monkeypatch):
    monkeypatch.setattr(vectorstore, "_get_client", lambda: pytest.fail("no client call expected"))
    vectorstore.delete_chunks([])
