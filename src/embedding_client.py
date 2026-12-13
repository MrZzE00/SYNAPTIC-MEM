"""Embedding client shared by the MCP server, the API server and the prompt-capture hook.

Two local providers are supported, selected by EMBEDDING_PROVIDER:

  ollama        POST {host}/api/embeddings  {"model": ..., "prompt": text}  -> {"embedding": [...]}
  llama_server  POST {host}/v1/embeddings   {"model": ..., "input": text}   -> {"data": [{"embedding": [...]}]}

`llama_server` is llama.cpp's OpenAI-compatible server started with `--embedding`. Served from the same
GGUF file, both providers return the same vector up to its length (llama-server normalises to unit
length, Ollama does not), which cosine similarity ignores: switching provider needs no re-embedding.

Environment:
  EMBEDDING_PROVIDER  "ollama" (default) or "llama_server"
  EMBEDDING_HOST      base URL; defaults to OLLAMA_HOST or http://localhost:11434 for ollama,
                      and to http://127.0.0.1:10210 for llama_server
  EMBEDDING_MODEL     model name (default "nomic-embed-text"; informative for llama_server)

Security: the host must be loopback (SSRF protection), exactly as OLLAMA_HOST was validated before.
"""
import os
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx

VALID_PROVIDERS = frozenset({"ollama", "llama_server"})
ALLOWED_EMBEDDING_HOSTS = frozenset({"localhost", "127.0.0.1"})
DEFAULT_HOSTS = {"ollama": "http://localhost:11434", "llama_server": "http://127.0.0.1:10210"}


@dataclass(frozen=True)
class EmbeddingSettings:
    provider: str
    host: str
    model: str


def load_settings(environ=None) -> EmbeddingSettings:
    """Read and validate the embedding configuration. Raises ValueError when it is unsafe or unknown."""
    environ = os.environ if environ is None else environ
    provider = (environ.get("EMBEDDING_PROVIDER") or "ollama").strip().lower()
    if provider not in VALID_PROVIDERS:
        raise ValueError(f"EMBEDDING_PROVIDER must be one of {sorted(VALID_PROVIDERS)}. Got: {provider}")
    host = environ.get("EMBEDDING_HOST")
    if not host and provider == "ollama":
        host = environ.get("OLLAMA_HOST")
    host = (host or DEFAULT_HOSTS[provider]).rstrip("/")
    parsed = urlparse(host)
    if parsed.scheme not in {"http", "https"} or parsed.hostname not in ALLOWED_EMBEDDING_HOSTS:
        raise ValueError(
            f"Embedding host must be localhost or 127.0.0.1 for security. Got: {parsed.hostname}"
        )
    return EmbeddingSettings(provider, host, environ.get("EMBEDDING_MODEL") or "nomic-embed-text")


def build_request(settings: EmbeddingSettings, text: str) -> tuple[str, dict]:
    """Return the (url, JSON payload) pair for one embedding request."""
    if settings.provider == "llama_server":
        return f"{settings.host}/v1/embeddings", {"model": settings.model, "input": text}
    return f"{settings.host}/api/embeddings", {"model": settings.model, "prompt": text}


def parse_response(settings: EmbeddingSettings, data: dict) -> list[float]:
    """Extract the vector from a provider response. Raises ValueError when it is missing."""
    try:
        if settings.provider == "llama_server":
            embedding = data["data"][0]["embedding"]
        else:
            embedding = data["embedding"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ValueError(f"No embedding in {settings.provider} response") from exc
    if not embedding:
        raise ValueError(f"Empty embedding in {settings.provider} response")
    return embedding


async def fetch_embedding(text: str, settings: EmbeddingSettings | None = None, timeout: float = 30.0) -> list[float]:
    """Embed one text. Raises on HTTP error or malformed response."""
    settings = settings or load_settings()
    url, payload = build_request(settings, text)
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.post(url, json=payload)
        response.raise_for_status()
        return parse_response(settings, response.json())
