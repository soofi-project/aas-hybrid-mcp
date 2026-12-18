"""Put the service directory on sys.path.

pytest only prepends the tests/ directory itself, but the modules under test
are flat top-level scripts (app.py, events.py, …) in the service root.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest  # noqa: E402


@pytest.fixture
def main(tmp_path, monkeypatch):
    for key, value in {"WEAVIATE_HOST": "weaviate", "WEAVIATE_PORT": "8080",
                       "WEAVIATE_GRPC_PORT": "50051",
                       "TEMPLATES_OUTPUT_DIR": str(tmp_path / "out"), "CHUNK_SIZE": "1500",
                       "CHUNK_OVERLAP": "200", "EMBEDDING_BATCH_SIZE": "10",
                       "TEMPLATES_PUSH_CONCEPT_DESCRIPTIONS": "false",
                       "GENERATE_TEMPLATE_CLASSES": "true"}.items():
        monkeypatch.setenv(key, value)
    for dependency in ("weaviate", "httpx", "pymupdf4llm", "langchain_text_splitters"):
        pytest.importorskip(dependency)  # main.py's dependencies exist in the image's test stage
    monkeypatch.delitem(sys.modules, "main", raising=False)
    import main as module
    return module
