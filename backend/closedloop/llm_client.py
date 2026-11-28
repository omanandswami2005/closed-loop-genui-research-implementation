"""The single entry point for calls to the language model.

The rest of the code calls only ``generate_ast(prompt, seed=...)``. It returns
an ``LLMResponse`` whose ``text`` is the model's raw JSON text; parsing and
validation stay in the gate (``plant.admit``), so invalid output still renders
the deterministic fallback exactly as before.

Backends (environment ``LLM_BACKEND``):
    aistudio  (default) Gemini Developer API (Google AI Studio); reads
              ``GEMINI_API_KEY``.
    vertex    Gemini on Vertex AI.
    fake      offline stand-in for tests; never touches the network.

Shared settings (environment):
    GENUI_GEMINI_MODEL     model id (default gemini-3.7-flash)
    GENUI_GEMINI_TIMEOUT   seconds (default 30)
    GENUI_GEMINI_THINKING  thinking level LOW or HIGH (default LOW)

Vertex settings:
    GOOGLE_CLOUD_PROJECT   GCP project id (default omni-505707)
    GOOGLE_CLOUD_LOCATION  Vertex location (default global; gemini-3.7-flash
                           is served only on the global endpoint)
    Auth: on Cloud Run the access token comes from the metadata server.
    Elsewhere no header is added, which suits an environment whose egress
    proxy injects credentials; set GENUI_GEMINI_TOKEN to pass a token
    explicitly.

AI Studio settings:
    GEMINI_API_KEY         API key, read from the environment at call time
                           and sent only in the ``x-goog-api-key`` header.

Errors are raised to the caller (``httpx.HTTPError``, ``KeyError``,
``IndexError``, ``ValueError`` or ``LLMError``); ``GeminiPlant`` turns them
into a plant fault.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Callable, Protocol

import httpx

BACKENDS = ("vertex", "aistudio", "fake")

_METADATA_TOKEN = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
_AISTUDIO_HOST = "https://generativelanguage.googleapis.com/v1beta"


class LLMError(Exception):
    """Configuration problem detected at call time (for example a missing key)."""


@dataclass(frozen=True)
class LLMConfig:
    backend: str = field(default_factory=lambda: os.environ.get("LLM_BACKEND", "aistudio").strip().lower())
    model: str = field(default_factory=lambda: os.environ.get("GENUI_GEMINI_MODEL", "gemini-3.7-flash"))
    timeout_s: float = field(default_factory=lambda: float(os.environ.get("GENUI_GEMINI_TIMEOUT", "30")))
    thinking_level: str = field(default_factory=lambda: os.environ.get("GENUI_GEMINI_THINKING", "LOW"))
    temperature: float = 0.4
    # Vertex only
    project: str = field(default_factory=lambda: os.environ.get("GOOGLE_CLOUD_PROJECT", "omni-505707"))
    location: str = field(default_factory=lambda: os.environ.get("GOOGLE_CLOUD_LOCATION", "global"))


@dataclass(frozen=True)
class LLMResponse:
    text: str  # raw model text, expected to be one JSON object
    usage: dict = field(default_factory=dict)  # prompt_tokens, output_tokens, thought_tokens


class Backend(Protocol):
    config: LLMConfig

    def generate(self, prompt: str, seed: int | None) -> LLMResponse: ...


def _request_body(config: LLMConfig, prompt: str, seed: int | None) -> dict:
    gen = {
        "responseMimeType": "application/json",
        "temperature": config.temperature,
        "thinkingConfig": {"thinkingLevel": config.thinking_level},
    }
    if seed is not None:
        gen["seed"] = seed
    return {"contents": [{"role": "user", "parts": [{"text": prompt}]}], "generationConfig": gen}


def _parse(data: dict) -> LLMResponse:
    """Both Gemini APIs return the same generateContent response shape."""
    usage = data.get("usageMetadata", {})
    parts = data["candidates"][0]["content"]["parts"]
    return LLMResponse(
        text="".join(p.get("text", "") for p in parts if not p.get("thought")),
        usage={
            "prompt_tokens": usage.get("promptTokenCount", 0),
            "output_tokens": usage.get("candidatesTokenCount", 0),
            "thought_tokens": usage.get("thoughtsTokenCount", 0),
        },
    )


class VertexBackend:
    """Gemini on Vertex AI (the original call, unchanged)."""

    def __init__(self, config: LLMConfig | None = None, client: httpx.Client | None = None) -> None:
        self.config = config or LLMConfig(backend="vertex")
        self.client = client or httpx.Client(timeout=self.config.timeout_s)
        self._token: tuple[str, float] | None = None

    @property
    def url(self) -> str:
        c = self.config
        host = "aiplatform.googleapis.com" if c.location == "global" else f"{c.location}-aiplatform.googleapis.com"
        return f"https://{host}/v1/projects/{c.project}/locations/{c.location}/publishers/google/models/{c.model}:generateContent"

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        token = os.environ.get("GENUI_GEMINI_TOKEN")
        if not token and os.environ.get("K_SERVICE"):  # running on Cloud Run
            if self._token is None or self._token[1] < time.time() + 60:
                r = self.client.get(_METADATA_TOKEN, headers={"Metadata-Flavor": "Google"})
                r.raise_for_status()
                body = r.json()
                self._token = (body["access_token"], time.time() + body["expires_in"])
            token = self._token[0]
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def generate(self, prompt: str, seed: int | None) -> LLMResponse:
        r = self.client.post(self.url, headers=self._headers(), json=_request_body(self.config, prompt, seed))
        r.raise_for_status()
        return _parse(r.json())


class AIStudioBackend:
    """Gemini Developer API (Google AI Studio), authenticated by ``GEMINI_API_KEY``."""

    def __init__(self, config: LLMConfig | None = None, client: httpx.Client | None = None) -> None:
        self.config = config or LLMConfig(backend="aistudio")
        self.client = client or httpx.Client(timeout=self.config.timeout_s)

    @property
    def url(self) -> str:
        return f"{_AISTUDIO_HOST}/models/{self.config.model}:generateContent"

    def generate(self, prompt: str, seed: int | None) -> LLMResponse:
        key = os.environ.get("GEMINI_API_KEY", "").strip()
        if not key:
            raise LLMError("GEMINI_API_KEY is not set")
        headers = {"Content-Type": "application/json", "x-goog-api-key": key}
        r = self.client.post(self.url, headers=headers, json=_request_body(self.config, prompt, seed))
        r.raise_for_status()
        return _parse(r.json())


class FakeBackend:
    """Offline backend: answers every prompt with ``respond(prompt)``.

    The default answer is ``{}``, which the gate rejects, so the fallback
    template renders; tests pass their own responder for valid documents.
    """

    def __init__(self, respond: Callable[[str], str] | str = "{}", config: LLMConfig | None = None) -> None:
        self.config = config or LLMConfig(backend="fake")
        self._respond = respond if callable(respond) else (lambda _prompt, text=respond: text)
        self.prompts: list[str] = []

    def generate(self, prompt: str, seed: int | None) -> LLMResponse:
        self.prompts.append(prompt)
        return LLMResponse(self._respond(prompt), {})


def make_backend(config: LLMConfig | None = None, client: httpx.Client | None = None) -> Backend:
    config = config or LLMConfig()
    if config.backend == "vertex":
        return VertexBackend(config, client)
    if config.backend == "aistudio":
        return AIStudioBackend(config, client)
    if config.backend == "fake":
        return FakeBackend(config=config)
    raise ValueError(f"LLM_BACKEND must be one of {', '.join(BACKENDS)}; got {config.backend!r}")


_default: Backend | None = None


def default_backend() -> Backend:
    """The process-wide backend, built from the environment on first use."""
    global _default
    if _default is None:
        _default = make_backend()
    return _default


def set_backend(backend: Backend | None) -> None:
    """Replace the process-wide backend (``None`` rebuilds it from the environment)."""
    global _default
    _default = backend


def generate_ast(prompt: str, *, seed: int | None = None, backend: Backend | None = None) -> LLMResponse:
    """Ask the model for one CLT-UI document; returns its raw JSON text and token usage."""
    return (backend or default_backend()).generate(prompt, seed)
