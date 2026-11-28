"""The LLM client: backend selection, request shape per backend, and the gate.

Everything here is offline: HTTP goes to an ``httpx.MockTransport`` and the
fake backend never opens a connection.
"""

import json
import random
from pathlib import Path

import pytest

httpx = pytest.importorskip("httpx")

from closedloop import llm_client  # noqa: E402
from closedloop.ast_schema import Equation  # noqa: E402
from closedloop.gemini import GeminiConfig, GeminiPlant  # noqa: E402
from closedloop.plant import admit, build, plan  # noqa: E402
from closedloop.policy import SurrogatePolicy  # noqa: E402

EQ = Equation(a=3, b=4, c=19)
BUDGET = 0.35
DECISION = SurrogatePolicy().decide(0.3, BUDGET, 2, 2)
VALID = build(plan(BUDGET, DECISION), EQ).model_dump_json()


def _ok(text):
    return {
        "candidates": [{"content": {"parts": [{"text": "thinking", "thought": True}, {"text": text}]}}],
        "usageMetadata": {"promptTokenCount": 11, "candidatesTokenCount": 22, "thoughtsTokenCount": 33},
    }


def _mock(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for var in ("LLM_BACKEND", "GEMINI_API_KEY", "GENUI_GEMINI_TOKEN", "K_SERVICE"):
        monkeypatch.delenv(var, raising=False)
    llm_client.set_backend(None)
    yield
    llm_client.set_backend(None)


@pytest.mark.parametrize(
    "name,cls",
    [("vertex", llm_client.VertexBackend), ("aistudio", llm_client.AIStudioBackend), ("fake", llm_client.FakeBackend)],
)
def test_backend_selected_by_env(monkeypatch, name, cls):
    monkeypatch.setenv("LLM_BACKEND", name)
    assert isinstance(llm_client.default_backend(), cls)


def test_default_backend_is_aistudio():
    assert isinstance(llm_client.make_backend(), llm_client.AIStudioBackend)


def test_unknown_backend_is_rejected():
    with pytest.raises(ValueError, match="LLM_BACKEND"):
        llm_client.make_backend(llm_client.LLMConfig(backend="openai"))


def test_vertex_request(monkeypatch):
    monkeypatch.setenv("GENUI_GEMINI_TOKEN", "tok")
    seen = {}

    def api(request):
        seen["url"], seen["auth"], seen["body"] = str(request.url), request.headers.get("authorization"), json.loads(request.content)
        return httpx.Response(200, json=_ok(VALID))

    cfg = llm_client.LLMConfig(backend="vertex", project="p1", location="global", model="m1")
    res = llm_client.generate_ast("hi", seed=7, backend=llm_client.make_backend(cfg, _mock(api)))
    assert seen["url"] == "https://aiplatform.googleapis.com/v1/projects/p1/locations/global/publishers/google/models/m1:generateContent"
    assert seen["auth"] == "Bearer tok"
    assert seen["body"]["contents"][0]["parts"][0]["text"] == "hi"
    assert seen["body"]["generationConfig"]["seed"] == 7
    assert seen["body"]["generationConfig"]["responseMimeType"] == "application/json"
    assert res.text == VALID and res.usage == {"prompt_tokens": 11, "output_tokens": 22, "thought_tokens": 33}


def test_vertex_regional_host():
    cfg = llm_client.LLMConfig(backend="vertex", project="p", location="us-central1", model="m")
    assert llm_client.VertexBackend(cfg).url.startswith("https://us-central1-aiplatform.googleapis.com/")


def test_aistudio_request_sends_key_only_in_header(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k-123")
    seen = {}

    def api(request):
        seen["url"], seen["key"], seen["auth"] = str(request.url), request.headers.get("x-goog-api-key"), request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=_ok(VALID))

    cfg = llm_client.LLMConfig(backend="aistudio", model="m1")
    res = llm_client.generate_ast("hi", seed=7, backend=llm_client.make_backend(cfg, _mock(api)))
    assert seen["url"] == "https://generativelanguage.googleapis.com/v1beta/models/m1:generateContent"
    assert seen["key"] == "k-123" and seen["auth"] is None and "k-123" not in seen["url"]
    assert seen["body"]["generationConfig"]["seed"] == 7
    assert res.text == VALID and res.usage["thought_tokens"] == 33


def test_aistudio_without_key_falls_back_without_network():
    def api(request):  # pragma: no cover - must not be reached
        raise AssertionError("no request without a key")

    plant = GeminiPlant(GeminiConfig(llm=llm_client.LLMConfig(backend="aistudio")),
                        backend=llm_client.AIStudioBackend(llm_client.LLMConfig(backend="aistudio"), _mock(api)))
    em = plant.generate(BUDGET, DECISION, EQ, random.Random(0))
    assert em.fault == "plant_error: LLMError" and em.text == ""
    assert admit(em.text, BUDGET, DECISION, EQ).fallback_used


@pytest.mark.parametrize("name", ["vertex", "aistudio"])
def test_plant_output_goes_through_the_same_gate(monkeypatch, name):
    monkeypatch.setenv("GENUI_GEMINI_TOKEN", "tok")
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    cfg = llm_client.LLMConfig(backend=name)
    plant = GeminiPlant(GeminiConfig(llm=cfg), backend=llm_client.make_backend(cfg, _mock(lambda r: httpx.Response(200, json=_ok(VALID)))))
    em = plant.generate(BUDGET, DECISION, EQ, random.Random(0))
    adm = admit(em.text, BUDGET, DECISION, EQ)
    assert em.fault is None and adm.schema_valid and adm.within_budget and not adm.fallback_used
    assert plant.last_usage["output_tokens"] == 22 and plant.last_latency_ms is not None


@pytest.mark.parametrize("name", ["vertex", "aistudio"])
def test_http_error_becomes_plant_fault(monkeypatch, name):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    cfg = llm_client.LLMConfig(backend=name)
    plant = GeminiPlant(GeminiConfig(llm=cfg), backend=llm_client.make_backend(cfg, _mock(lambda r: httpx.Response(429, json={}))))
    em = plant.generate(BUDGET, DECISION, EQ, random.Random(0))
    assert em.fault == "plant_error: HTTPStatusError 429"
    assert admit(em.text, BUDGET, DECISION, EQ).fallback_used


def test_fake_backend_offline():
    fake = llm_client.FakeBackend(VALID)
    plant = GeminiPlant(backend=fake)
    em = plant.generate(BUDGET, DECISION, EQ, random.Random(0))
    assert admit(em.text, BUDGET, DECISION, EQ).within_budget and "M_I*" in fake.prompts[0]
    # default fake answer is rejected by the gate, so the fallback renders
    em = GeminiPlant(backend=llm_client.FakeBackend()).generate(BUDGET, DECISION, EQ, random.Random(0))
    assert admit(em.text, BUDGET, DECISION, EQ).fallback_used


def test_no_module_calls_a_google_api_except_llm_client():
    pkg = Path(llm_client.__file__).parent
    offenders = [
        p.relative_to(pkg).as_posix()
        for p in pkg.rglob("*.py")
        if p.name != "llm_client.py"
        and any(s in p.read_text() for s in ("googleapis.com", "google.genai", "google.generativeai", "vertexai"))
    ]
    assert offenders == []
