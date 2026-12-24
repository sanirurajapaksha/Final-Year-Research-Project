"""M4's model client: cost record and run cap, with the model replaced by a fake (no API calls)."""

import json
from dataclasses import replace

import pytest

from argus.diagnosis.loop.controller import ScoreAnswer
from argus.diagnosis.ports.base import LLMUnavailable
from argus.diagnosis.prompts import PROMPTS
from argus.integrations.sregym.runlog import RunLog
from argus.integrations.sregym.switches import read_run_cap, read_switches
from argus.llm.client import LLMError
from argus.orchestration import spend
from argus.orchestration.spend import BudgetStop, RoutingLLM

USAGE = {
    "prompt_tokens": 100,
    "completion_tokens": 20,
    "prompt_tokens_details": {"cached_tokens": 60, "cache_write_tokens": 10},
    "cost": 0.4,
}


@pytest.fixture
def model(monkeypatch):
    """A fake complete_json: answers with `reply` and keeps what it was sent."""
    fake = {"reply": '{"verdicts": []}', "usage": dict(USAGE), "sent": []}

    def complete(prompt, schema, name, timeout_s, max_tokens, reasoning=None, session_id=None):
        fake["sent"].append({"model": name, "session_id": session_id})
        if isinstance(fake["reply"], Exception):
            raise fake["reply"]
        return fake["reply"], fake["usage"]

    monkeypatch.setattr(spend, "complete_json", complete)
    monkeypatch.setitem(PROMPTS, "score", replace(PROMPTS["score"], render=lambda **variables: "prompt"))
    return fake


def ask(client):
    return client.structured("score", ScoreAnswer)


def test_records_tokens_and_cost_of_each_call(model):
    client = RoutingLLM("some/model", "run-1")

    ask(client)

    assert model["sent"] == [{"model": "some/model", "session_id": "run-1"}]
    assert client.calls[0]["record"] == {
        "input_tokens": 100,
        "cached_input_tokens": 60,
        "cache_creation_input_tokens": 10,
        "output_tokens": 20,
        "total_tokens": 120,
        "cost": 0.4,
    }
    assert client.usage == {"calls": 1, "failed": 0, "prompt_tokens": 100, "completion_tokens": 20}


def test_no_call_is_made_once_the_cap_is_reached(model):
    client = RoutingLLM("some/model", "run-1", run_cap=0.8)
    ask(client)
    ask(client)  # 0.4 + 0.4 reaches the cap exactly

    with pytest.raises(LLMUnavailable, match="stopped: budget"):
        ask(client)
    with pytest.raises(BudgetStop):
        client.complete("prompt", {})

    assert len(model["sent"]) == 2
    assert client.usage["calls"] == 2
    assert client.stopped.startswith("stopped: budget")


def test_a_reply_without_a_cost_stops_a_capped_run_only(model):
    del model["usage"]["cost"]
    capped = RoutingLLM("some/model", "run-1", run_cap=5)
    uncapped = RoutingLLM("some/model", "run-2")

    ask(capped)
    ask(uncapped)

    assert "no cost" in capped.stopped
    assert not uncapped.stopped


def test_a_failed_call_is_kept_without_a_record(model):
    model["reply"] = LLMError("network")
    client = RoutingLLM("some/model", "run-1", run_cap=1)

    with pytest.raises(LLMUnavailable):
        ask(client)

    assert client.calls[0]["status"] == "error"
    assert client.calls[0]["record"] == {}
    assert client.usage["failed"] == 1


def test_an_invalid_reply_is_still_paid_for(model):
    model["reply"] = "not json"
    client = RoutingLLM("some/model", "run-1")

    with pytest.raises(ValueError):
        ask(client)

    assert client.calls[0]["status"] == "invalid"
    assert float(client.spent) == pytest.approx(0.4)


def test_the_run_log_gets_the_cost_and_one_budget_stop(model, tmp_path):
    client = RoutingLLM("some/model", "run-1", run_cap=0.4)
    log = RunLog(tmp_path / "run.jsonl")

    ask(client)
    log.model_calls(client, "M2")
    log.model_calls(client, "M2")
    log.close()

    text = (tmp_path / "run.jsonl").read_text(encoding="utf-8")
    assert text.count('"budget_stop"') == 1
    assert '"cached_input_tokens": 60' in text
    assert log.totals()["cost"] == pytest.approx(0.4)


@pytest.mark.parametrize("cap", [0, -1])
def test_a_cap_must_be_positive(cap):
    with pytest.raises(ValueError):
        RoutingLLM("some/model", "run-1", run_cap=cap)


def test_switches_accept_m4_on_and_read_the_cap(monkeypatch):
    monkeypatch.setenv("ARGUS_M4", "on")
    monkeypatch.delenv("ARGUS_M4_RUN_CAP", raising=False)
    assert read_switches().m4
    assert read_run_cap() is None

    monkeypatch.setenv("ARGUS_M4_RUN_CAP", "2.5")
    assert read_run_cap() == 2.5

    for bad in ("0", "-1", "nan", "inf", "two"):
        monkeypatch.setenv("ARGUS_M4_RUN_CAP", bad)
        with pytest.raises(ValueError):
            read_run_cap()


def test_saves_each_prompt_only_when_a_folder_is_set(model, monkeypatch, tmp_path):
    monkeypatch.delenv("ARGUS_M4_PROMPT_DIR", raising=False)
    ask(RoutingLLM("some/model", "run-1"))
    assert not list(tmp_path.iterdir())

    monkeypatch.setenv("ARGUS_M4_PROMPT_DIR", str(tmp_path))
    ask(RoutingLLM("some/model", "run-2"))

    row = json.loads((tmp_path / "prompts.jsonl").read_text(encoding="utf-8"))
    assert (row["session_id"], row["task"], row["prompt"]) == ("run-2", "score", "prompt")
    assert row["schema"] and row["max_tokens"]
