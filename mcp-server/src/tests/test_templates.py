"""Template tools: the index groups versions; get_template resolves through the index only."""

import json

import pytest

from aas_hybrid_mcp.tools import templates

INDEX = [
    {"name": "Plate", "version": "1.0.0", "idShort": "Plate", "semanticId": "https://example.org/p/1/0",
     "description": "old"},
    {"name": "Plate", "version": "2.0.0", "idShort": "Plate", "semanticId": "https://example.org/p/2/0",
     "description": "new"},
    {"name": "Plate", "version": "2.0.1", "idShort": "Plate", "semanticId": "https://example.org/p/2/0",
     "description": "newer"},
    {"name": "Family/Part 1", "version": "1.0.0", "idShort": "P1", "semanticId": "https://example.org/f1",
     "description": ""},
]


class _FakeMCP:
    def __init__(self):
        self.fns = {}

    def tool(self, **_kwargs):
        def decorator(fn):
            self.fns[fn.__name__] = fn
            return fn
        return decorator


@pytest.fixture
def get_template(tmp_path, monkeypatch):
    (tmp_path / "index.json").write_text(json.dumps(INDEX), encoding="utf-8")
    for e in INDEX:
        (tmp_path / templates._safe_file_name(e["name"], e["version"])).write_text(
            json.dumps({**e, "elements": []}), encoding="utf-8")
    (tmp_path / "secret.json").write_text('{"secret": 1}', encoding="utf-8")
    monkeypatch.setattr(templates, "TEMPLATES_DIR", tmp_path)
    mcp = _FakeMCP()
    templates.register(mcp)
    return lambda *a, **k: json.loads(mcp.fns["get_template"](*a, **k))


def test_the_index_groups_versions_by_semantic_id():
    plate, family = templates._group_index([dict(e, graphSemanticIds=[]) for e in INDEX])
    assert plate["name"] == "Plate" and plate["description"] == "newer"
    assert [g["versions"] for g in plate["versions"]] == [["2.0.1", "2.0.0"], ["1.0.0"]]
    assert family["versions"][0]["semanticId"] == "https://example.org/f1"


def test_newest_by_default_a_version_or_a_prefix_on_request(get_template):
    assert get_template("Plate")["version"] == "2.0.1"
    assert get_template("plate", "2.0")["version"] == "2.0.1"
    assert get_template("Plate", "1.0.0")["description"] == "old"
    assert get_template("Family/Part 1")["idShort"] == "P1"


def test_unknown_names_and_versions(get_template):
    assert get_template("Plate", "3.0")["versions"] == ["1.0.0", "2.0.0", "2.0.1"]
    assert "available" in get_template("Nope")


def test_a_path_never_reaches_the_file_system(get_template):
    for name in ("../secret", "secret", "..\\secret", "/etc/passwd"):
        assert "error" in get_template(name)


def test_the_plain_file_of_older_syncs_serves_the_newest_version_only(get_template, tmp_path):
    for e in INDEX:
        (tmp_path / templates._safe_file_name(e["name"], e["version"])).unlink()
    (tmp_path / "Plate.json").write_text(json.dumps({"version": "2.0.1"}), encoding="utf-8")
    assert get_template("Plate")["version"] == "2.0.1"
    assert "error" in get_template("Plate", "1.0.0")
