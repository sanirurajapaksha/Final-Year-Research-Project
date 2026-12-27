"""Moving up to the stronger model, with the model replaced by a fake (no API calls)."""

from dataclasses import replace

import pytest

from argus.contracts import GateDecision, SafetyVerdict
from argus.diagnosis.loop.llm_fixer import FixAnswer
from argus.diagnosis.prompts import PROMPTS
from argus.integrations.sregym import agent
from argus.integrations.sregym.runlog import RunLog
from argus.orchestration import spend
from argus.orchestration.spend import RoutingLLM

PROVEN = {"violated_invariants": ["I1"], "counterexample": {"replicas after": 1}}


def verdict(decision=GateDecision.BLOCK, **fields):
    return SafetyVerdict(command="kubectl scale", decision=decision, reason="r", **fields)


@pytest.fixture
def sent(monkeypatch):
    models = []

    def complete(prompt, schema, name, timeout_s, max_tokens, reasoning=None, session_id=None):
        models.append(name)
        return "", {"prompt_tokens": 1, "completion_tokens": 1, "cost": 0.001}

    monkeypatch.setattr(spend, "complete_json", complete)
    for task in ("fix", "score"):
        monkeypatch.setitem(PROMPTS, task, replace(PROMPTS[task], render=lambda **variables: "p"))
    return models


def ask(client, task):
    with pytest.raises(spend.LLMUnavailable):  # the fake replies are empty; only the model matters
        client.structured(task, FixAnswer)


def test_only_fix_moves_up_and_it_stays_up(sent):
    client = RoutingLLM("cheap", "run", run_cap=1, strong_model="strong")

    ask(client, "fix")
    assert client.escalate([verdict(**PROVEN)]) == "kubectl scale"
    ask(client, "fix")
    ask(client, "score")
    assert client.escalate([verdict(**PROVEN)]) == ""
    ask(client, "fix")

    assert sent == ["cheap", "strong", "cheap", "strong"]
    assert [call["model"] for call in client.calls] == sent


@pytest.mark.parametrize(
    "blocked",
    [
        verdict(),  # M3 couldn't check: no rule, no counterexample
        verdict(violated_invariants=["I1"]),
        verdict(counterexample={"x": 1}),
        verdict(GateDecision.APPROVE, **PROVEN),
    ],
)
def test_a_verdict_without_proof_does_not_move_up(sent, blocked):
    client = RoutingLLM("cheap", "run", run_cap=1, strong_model="strong")

    assert client.escalate([blocked]) == ""
    ask(client, "fix")

    assert sent == ["cheap"]


def test_no_stronger_model_means_no_move(sent):
    assert RoutingLLM("cheap", "run", run_cap=1).escalate([verdict(**PROVEN)]) == ""


def test_a_stronger_model_needs_a_cap():
    with pytest.raises(ValueError, match="run_cap"):
        RoutingLLM("cheap", "run", strong_model="strong")


def test_m2seam_moves_up_before_m2_writes_the_new_fix(monkeypatch, tmp_path):
    client = RoutingLLM("cheap", "run", run_cap=1, strong_model="strong")
    seen = []

    class Result:
        def model_dump(self, mode):
            return {}

    def diagnose(context, blocked, **rest):
        seen.append(client.escalated)
        return Result()

    monkeypatch.setattr(agent, "diagnose", diagnose)
    log = RunLog(tmp_path / "log.jsonl")

    agent.M2Seam(None, client, None, log)(None, feedback=[verdict(**PROVEN)])

    assert seen == [True]
    assert '"event": "escalation"' in log.path.read_text(encoding="utf-8")
