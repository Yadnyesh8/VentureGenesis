"""Provider failover in app/core/llm.py. The HTTP layer is faked, so no key is needed."""
import httpx
import pytest

from app.core import llm
from app.core.config import settings

OK = {"choices": [{"message": {"content": '{"a": 1}'}}]}


@pytest.fixture
def calls(monkeypatch):
    """Two keyed providers, no throttle or pauses, and a log of what was sent."""
    for name in ("GEMINI", "GROQ", "OPENROUTER", "FEATHERLESS"):
        monkeypatch.setattr(settings, f"{name}_API_KEY", "")
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "g")
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY", "o")
    monkeypatch.setattr(settings, "LLM_PROVIDER", "gemini")
    monkeypatch.setattr(llm, "_last_good", None)
    monkeypatch.setattr(llm, "_benched", {})
    monkeypatch.setattr(llm, "_throttle", lambda provider, model: None)
    # Sleeping moves the clock instead of waiting.
    clock = [1000.0]
    monkeypatch.setattr(llm.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(llm.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    monkeypatch.setattr(llm, "_calls", {})
    return []


def _serve(monkeypatch, calls, reply):
    def post(url, json, headers, timeout):
        calls.append({"url": url, **json})
        status, body = reply(url, json)
        return httpx.Response(status, json=body)

    monkeypatch.setattr(llm.httpx, "post", post)


def test_gemini_answers_first(monkeypatch, calls):
    _serve(monkeypatch, calls, lambda u, j: (200, OK))
    assert llm.complete("x") == {"a": 1}
    assert len(calls) == 1
    assert "generativelanguage" in calls[0]["url"]


def test_daily_quota_moves_to_next_provider(monkeypatch, calls):
    def reply(url, body):
        if "generativelanguage" in url:
            return 429, {"error": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}
        return 200, OK

    _serve(monkeypatch, calls, reply)
    assert llm.complete("x") == {"a": 1}
    # Gemini's daily quota is per model, so each is tried once before moving on.
    assert len({c["model"] for c in calls}) == len(calls) == 4


def test_openrouter_daily_quota_covers_the_whole_key(monkeypatch, calls):
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "")
    monkeypatch.setattr(settings, "OPENROUTER_MODEL", "some/model:free")
    _serve(monkeypatch, calls, lambda u, j: (429, {"error": "free-models-per-day"}))
    with pytest.raises(llm.LLMError, match="daily free quota"):
        llm.complete("x")
    assert len(calls) == 1


def test_spent_quota_is_remembered_between_calls(monkeypatch, calls):
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY", "")
    _serve(monkeypatch, calls, lambda u, j: (429, {"error": "requests per day"}))
    for _ in range(3):
        with pytest.raises(llm.LLMError, match="daily free quota"):
            llm.complete("x")
    assert len(calls) == 3  # one per model on the first call, none after


def test_per_minute_limit_gets_a_second_pass(monkeypatch, calls):
    def reply(url, body):
        return (200, OK) if len(calls) > 5 else (429, {"error": "Quota exceeded, per minute"})

    _serve(monkeypatch, calls, reply)
    assert llm.complete("x") == {"a": 1}


def test_a_full_model_is_skipped_while_another_has_room(monkeypatch, calls):
    monkeypatch.undo()
    monkeypatch.setattr(settings, "GROQ_API_KEY", "k")
    monkeypatch.setattr(settings, "GROQ_RPM", 1)
    monkeypatch.setattr(settings, "LLM_PROVIDER", "groq")
    for name in ("_benched", "_calls"):
        monkeypatch.setattr(llm, name, {})
    monkeypatch.setattr(llm, "_last_good", None)

    def no_sleep(s):
        raise AssertionError("slept while a model was free")

    monkeypatch.setattr(llm.time, "sleep", no_sleep)
    _serve(monkeypatch, calls, lambda u, j: (200, OK))
    for _ in range(3):
        llm.complete("x")
    assert len({c["model"] for c in calls}) == 3


def test_rejected_optional_fields_are_dropped(monkeypatch, calls):
    _serve(monkeypatch, calls, lambda u, j: (400, {}) if "response_format" in j else (200, OK))
    assert llm.complete("x") == {"a": 1}
    assert len(calls) == 2


def test_bad_key_is_not_retried_across_models(monkeypatch, calls):
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY", "")
    _serve(monkeypatch, calls, lambda u, j: (400, [{"error": {"message": "API key not valid."}}]))
    with pytest.raises(llm.LLMError, match="rejected the API key"):
        llm.complete("x")
    assert len(calls) == 1


def test_no_key_says_what_to_set(monkeypatch, calls):
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "")
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY", "")
    with pytest.raises(llm.LLMError, match="GROQ_API_KEY"):
        llm.complete("x")


def test_computed_endpoints_never_call_an_ai_model(monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app

    def boom(*a, **k):
        raise AssertionError("AI call from a computed endpoint")

    monkeypatch.setattr(llm, "complete", boom)
    client = TestClient(app)
    ref = {"metrics": {"startup_name": "T", "industry": "Fintech", "stage": "Seed",
                       "revenue": 500000, "expenses": 700000, "burn_rate": 20000, "runway": 10}}
    for path in ("failure", "funding", "health", "forecast", "voi", "agi/exposure"):
        assert client.post(f"/api/{path}", json=ref).status_code == 200, path
    assert client.post("/api/spinout/assess", json={"project": {}}).status_code == 200
