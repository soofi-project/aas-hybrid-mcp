"""process_json_templates: files and index for every version (main.py, with its dependencies)."""

import json
import sys

import pytest



@pytest.fixture
def main(tmp_path, monkeypatch):
    for key, value in {"WEAVIATE_HOST": "weaviate", "WEAVIATE_PORT": "8080",
                       "WEAVIATE_GRPC_PORT": "50051",
                       "TEMPLATES_OUTPUT_DIR": str(tmp_path / "out"), "CHUNK_SIZE": "1500",
                       "CHUNK_OVERLAP": "200", "EMBEDDING_BATCH_SIZE": "10",
                       "TEMPLATES_PUSH_CONCEPT_DESCRIPTIONS": "false"}.items():
        monkeypatch.setenv(key, value)
    for dependency in ("weaviate", "httpx", "pymupdf4llm", "langchain_text_splitters"):
        pytest.importorskip(dependency)  # main.py's dependencies exist in the image's test stage
    monkeypatch.delitem(sys.modules, "main", raising=False)
    import main as module
    return module


def test_every_version_gets_a_file_and_the_newest_the_plain_name(main, tmp_path):
    from test_discovery import write
    published = tmp_path / "published"
    write(published, "Plate", "1.0.0", "https://example.org/idta/plate/1/0")
    write(published, "Plate", "2.0.1", "https://example.org/idta/plate/2/0")
    write(published, "Family/Part 1", "1.0.0", "https://example.org/idta/f1/1/0")
    entries = main.process_json_templates(main.discover_templates(published))
    out = tmp_path / "out"
    assert [(e["name"], e["version"]) for e in entries] == [
        ("Family/Part 1", "1.0.0"), ("Plate", "1.0.0"), ("Plate", "2.0.1")]
    assert json.loads((out / "index.json").read_text(encoding="utf-8")) == entries
    assert json.loads((out / "Plate.json").read_text(encoding="utf-8"))["version"] == "2.0.1"
    assert (out / "Plate@1.0.0.json").is_file() and (out / "Family_Part 1@1.0.0.json").is_file()


def test_the_cd_switch_is_required(monkeypatch, main):
    monkeypatch.setenv("TEMPLATES_PUSH_CONCEPT_DESCRIPTIONS", "yes")
    monkeypatch.delitem(sys.modules, "main")
    with pytest.raises(RuntimeError, match="true' or 'false"):
        import main  # noqa: F401
