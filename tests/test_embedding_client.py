"""Tests du client d'embedding (fournisseurs ollama et llama_server) — sans appel réseau."""
import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import embedding_client as ec  # noqa: E402


def settings(provider, host=None):
    env = {"EMBEDDING_PROVIDER": provider}
    if host:
        env["EMBEDDING_HOST"] = host
    return ec.load_settings(env)


class TestSettings:
    def test_default_is_ollama_on_legacy_host(self):
        s = ec.load_settings({})
        assert (s.provider, s.host, s.model) == ("ollama", "http://localhost:11434", "nomic-embed-text")

    def test_ollama_keeps_honouring_ollama_host(self):
        assert ec.load_settings({"OLLAMA_HOST": "http://127.0.0.1:11434"}).host == "http://127.0.0.1:11434"

    def test_llama_server_default_host(self):
        assert settings("llama_server").host == "http://127.0.0.1:10210"

    def test_llama_server_ignores_ollama_host(self):
        s = ec.load_settings({"EMBEDDING_PROVIDER": "llama_server", "OLLAMA_HOST": "http://localhost:11434"})
        assert s.host == "http://127.0.0.1:10210"

    def test_embedding_host_overrides_and_strips_slash(self):
        assert settings("llama_server", "http://localhost:9999/").host == "http://localhost:9999"

    def test_unknown_provider_rejected(self):
        with pytest.raises(ValueError, match="EMBEDDING_PROVIDER"):
            settings("openai")

    @pytest.mark.parametrize("host", ["http://evil.example.com:10210", "http://10.0.0.5:10210", "ftp://localhost:10210"])
    def test_non_loopback_host_rejected(self, host):
        with pytest.raises(ValueError, match="localhost"):
            settings("llama_server", host)

    def test_remote_ollama_host_rejected(self):
        with pytest.raises(ValueError):
            ec.load_settings({"OLLAMA_HOST": "http://evil.example.com:11434"})


class TestContract:
    def test_ollama_request_and_response(self):
        s = settings("ollama")
        assert ec.build_request(s, "salut") == (
            "http://localhost:11434/api/embeddings", {"model": "nomic-embed-text", "prompt": "salut"})
        assert ec.parse_response(s, {"embedding": [0.1, 0.2]}) == [0.1, 0.2]

    def test_llama_server_request_and_response(self):
        s = settings("llama_server")
        assert ec.build_request(s, "salut") == (
            "http://127.0.0.1:10210/v1/embeddings", {"model": "nomic-embed-text", "input": "salut"})
        assert ec.parse_response(s, {"data": [{"embedding": [0.3, 0.4]}]}) == [0.3, 0.4]

    @pytest.mark.parametrize("provider,body", [
        ("ollama", {}), ("ollama", {"embedding": []}),
        ("llama_server", {}), ("llama_server", {"data": []}), ("llama_server", {"data": [{"embedding": []}]}),
        ("llama_server", {"embedding": [0.1]}),  # réponse au format de l'autre fournisseur
    ])
    def test_missing_embedding_raises(self, provider, body):
        with pytest.raises(ValueError):
            ec.parse_response(settings(provider), body)


class TestFetch:
    @staticmethod
    def _fake_client(monkeypatch, body, seen, status_error=None):
        class FakeResponse:
            def raise_for_status(self):
                if status_error:
                    raise status_error

            def json(self):
                return body

        class FakeClient:
            def __init__(self, timeout):
                seen["timeout"] = timeout

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def post(self, url, json):
                seen["url"], seen["payload"] = url, json
                return FakeResponse()

        monkeypatch.setattr(ec.httpx, "AsyncClient", FakeClient)

    def test_fetch_from_llama_server(self, monkeypatch):
        seen = {}
        self._fake_client(monkeypatch, {"data": [{"embedding": [1.0, 0.0]}]}, seen)
        vector = asyncio.run(ec.fetch_embedding("salut", settings("llama_server"), timeout=5.0))
        assert vector == [1.0, 0.0]
        assert seen == {"timeout": 5.0, "url": "http://127.0.0.1:10210/v1/embeddings",
                        "payload": {"model": "nomic-embed-text", "input": "salut"}}

    def test_fetch_from_ollama(self, monkeypatch):
        seen = {}
        self._fake_client(monkeypatch, {"embedding": [0.5]}, seen)
        assert asyncio.run(ec.fetch_embedding("salut", settings("ollama"))) == [0.5]
        assert seen["url"] == "http://localhost:11434/api/embeddings"

    def test_http_error_propagates(self, monkeypatch):
        self._fake_client(monkeypatch, {}, {}, status_error=RuntimeError("HTTP 500"))
        with pytest.raises(RuntimeError):
            asyncio.run(ec.fetch_embedding("salut", settings("llama_server")))
