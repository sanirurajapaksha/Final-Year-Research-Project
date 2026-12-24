"""Replay of saved prompts, with the model replaced by a fake (no API calls)."""

import json

import pytest

from argus.llm.client import LLMError
from argus.orchestration import spend
from argus.orchestration.replay import main, replay

ROW = {"task": "fix", "prompt": "p", "schema": {}, "timeout_s": 5, "max_tokens": 10, "reasoning": None}


@pytest.fixture
def sent(monkeypatch):
    calls = []

    def complete(prompt, schema, name, timeout_s, max_tokens, reasoning=None, session_id=None):
        calls.append((name, prompt))
        if name == "broken/model":
            raise LLMError("down")
        return "{}", {"prompt_tokens": 8, "completion_tokens": 9, "cost": 0.4}

    monkeypatch.setattr(spend, "complete_json", complete)
    return calls


def test_every_model_gets_the_same_prompts(sent):
    results = replay([ROW, ROW | {"prompt": "q"}], ["a/cheap", "b/strong"], cap=10)

    assert sent == [("a/cheap", "p"), ("a/cheap", "q"), ("b/strong", "p"), ("b/strong", "q")]
    assert [r["status"] for r in results] == ["ok"] * 4


def test_the_cap_is_per_model(sent):
    results = replay([ROW, ROW], ["a/cheap", "b/strong"], cap=0.4)

    assert len(sent) == 2
    assert [r["status"].startswith("stopped: budget") for r in results] == [False, True, False, True]


def test_a_failed_call_does_not_end_the_replay(sent):
    results = replay([ROW], ["broken/model", "b/strong"], cap=1)

    assert [r["status"] for r in results] == ["error: down", "ok"]


def test_reads_and_writes_json_lines(sent, tmp_path, capsys):
    prompts, out = tmp_path / "prompts.jsonl", tmp_path / "out.jsonl"
    prompts.write_text(json.dumps(ROW) + "\n", encoding="utf-8")

    main([str(prompts), "--model", "a/cheap", "--cap", "1", "--out", str(out)])

    assert json.loads(out.read_text(encoding="utf-8"))["record"]["cost"] == 0.4
    assert "1 of 1 answered, 0.400000 credits" in capsys.readouterr().out
