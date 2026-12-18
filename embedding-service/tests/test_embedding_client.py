"""The "openai" provider must send text, not tiktoken ids.

langchain's default (``check_embedding_ctx_length=True``) tokenizes with
tiktoken and sends the ids; an OpenAI-compatible endpoint serving another
model (qwen3-embedding-8b on vLLM) reads them with its own vocabulary and
returns vectors of unrelated tokens, without any error.
"""

import pytest

pytest.importorskip("langchain_openai")

import config  # noqa: E402


def test_openai_provider_sends_plain_text(monkeypatch):
    monkeypatch.setenv("EMBEDDING_MODEL", "openai:qwen3-embedding-8b")
    monkeypatch.setenv("OPENAI_API_KEY", "dummy")
    model = config.get_embedding_model()

    sent = []

    def create(**kwargs):
        sent.append(kwargs["input"])
        return {"data": [{"embedding": [1.0, 0.0]} for _ in kwargs["input"]]}

    monkeypatch.setattr(model, "client", type("Client", (), {"create": staticmethod(create)})())

    model.embed_documents(["battery state of health", "asset location"])
    model.embed_query("Wartungsintervall")

    assert sent == [["battery state of health", "asset location"], ["Wartungsintervall"]]
