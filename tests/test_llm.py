"""Gemini retry and fallback, with a fake client (no network)."""

from types import SimpleNamespace

import pytest
from google.genai import errors
from pydantic import BaseModel

from fitness_agents import config, llm


class Answer(BaseModel):
    ok: bool


def overloaded():
    return errors.ServerError(503, {"error": {"code": 503, "message": "high demand", "status": "UNAVAILABLE"}})


def quota():
    return errors.ClientError(429, {"error": {"code": 429, "message": "quota", "status": "RESOURCE_EXHAUSTED"}})


class FakeModels:
    def __init__(self, failures):
        self.failures = failures  # model name -> list of exceptions to raise, in order
        self.calls = []

    def generate_content(self, model, contents, config):
        self.calls.append(model)
        queue = self.failures.get(model, [])
        if queue:
            raise queue.pop(0)
        return SimpleNamespace(text='{"ok": true}')


def deadline():
    return errors.ServerError(504, {"error": {"code": 504, "message": "Deadline expired", "status": "DEADLINE_EXCEEDED"}})


@pytest.fixture(autouse=True)
def clear_bench(monkeypatch):
    monkeypatch.setattr(llm, "_benched_until", {})


@pytest.fixture
def fake_gemini(monkeypatch):
    monkeypatch.setattr(config, "PROVIDER", "gemini")
    monkeypatch.setattr(config, "MODEL", "gemini-3.8-flash")
    monkeypatch.setattr(config, "FAST_MODEL", "gemini-3.5-flash-lite")
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)

    def install(failures):
        models = FakeModels(failures)
        monkeypatch.setattr(llm, "_gemini_client", SimpleNamespace(models=models))
        return models

    return install


def test_retries_same_model_when_briefly_overloaded(fake_gemini):
    models = fake_gemini({"gemini-3.8-flash": [overloaded()]})
    assert llm.ask("sys", "hi", Answer, effort="medium").ok
    assert models.calls == ["gemini-3.8-flash", "gemini-3.8-flash"]


def test_falls_back_to_next_model(fake_gemini):
    models = fake_gemini({"gemini-3.8-flash": [overloaded()] * 3, "gemini-3.6-flash": [quota()]})
    assert llm.ask("sys", "hi", Answer, effort="medium").ok
    assert models.calls == ["gemini-3.8-flash"] * 3 + ["gemini-3.6-flash", "gemini-3.5-flash-lite"]


def test_gives_up_with_a_helpful_message(fake_gemini):
    fake_gemini({m: [overloaded()] * 3 for m in ("gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite")})
    with pytest.raises(llm.LLMError, match="ollama"):
        llm.ask("sys", "hi", Answer, effort="medium")


def test_quick_jobs_use_the_fast_model_first(fake_gemini):
    models = fake_gemini({"gemini-3.5-flash-lite": [quota()]})
    assert llm.ask("sys", "hi", Answer, effort="low").ok
    assert models.calls == ["gemini-3.5-flash-lite", "gemini-3.6-flash"]


def test_waits_for_quota_reset_then_tries_once_more(fake_gemini, monkeypatch):
    slept = []
    monkeypatch.setattr(llm.time, "sleep", slept.append)
    models = fake_gemini({m: [quota()] for m in ("gemini-3.5-flash-lite", "gemini-3.6-flash", "gemini-3.8-flash")})
    assert llm.ask("sys", "hi", Answer, effort="low").ok
    assert models.calls == ["gemini-3.5-flash-lite", "gemini-3.6-flash", "gemini-3.8-flash", "gemini-3.5-flash-lite"]
    assert max(slept) == 15.0  # no RetryInfo in the fake error, so the default wait


def test_a_timed_out_model_is_skipped_at_once_and_benched(fake_gemini):
    """Seen live: gemini-3.8-flash returned 504 after 38 s; retrying it 3 times stalled plans for minutes."""
    models = fake_gemini({"gemini-3.8-flash": [deadline()]})
    assert llm.ask("sys", "hi", Answer, effort="medium").ok
    assert models.calls == ["gemini-3.8-flash", "gemini-3.6-flash"]  # no retry on the slow model
    models.calls.clear()
    assert llm.ask("sys", "again", Answer, effort="medium").ok
    assert models.calls == ["gemini-3.6-flash"]  # benched model goes to the back for the next call


def test_a_malformed_answer_is_asked_again_once(fake_gemini, monkeypatch):
    answers = iter(['{"ok": tr', '{"ok": true}'])
    models = fake_gemini({})
    monkeypatch.setattr(models, "generate_content", lambda model, contents, config: SimpleNamespace(text=next(answers)))
    assert llm.ask("sys", "hi", Answer).ok


def test_two_malformed_answers_give_a_clear_error(fake_gemini, monkeypatch):
    models = fake_gemini({})
    monkeypatch.setattr(models, "generate_content", lambda model, contents, config: SimpleNamespace(text="not json"))
    with pytest.raises(llm.LLMError, match="expected format"):
        llm.ask("sys", "hi", Answer)
