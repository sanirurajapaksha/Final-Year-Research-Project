import json
from pathlib import Path

import pytest

from argus.contracts import SemanticContext

CONTEXTS = Path(__file__).resolve().parents[3] / "data" / "fixtures" / "m2" / "contexts"


@pytest.fixture(autouse=True)
def no_real_llm(monkeypatch):
    """M2's unit tests never call the real model, even when the developer's shell has a key set."""
    monkeypatch.delenv("ARGUS_LLM_API_KEY", raising=False)
    monkeypatch.delenv("ARGUS_M2_USE_LLM", raising=False)


@pytest.fixture(autouse=True)
def version_built_in_the_test(monkeypatch):
    """M2's unit tests run the version of M2 they build, never one picked in the developer's shell."""
    monkeypatch.delenv("ARGUS_M2_PRESET", raising=False)


@pytest.fixture(autouse=True)
def no_trajectory_from_the_shell(monkeypatch):
    """M2's unit tests write a trajectory only where a test asks for one, never into the repo's logs/."""
    monkeypatch.delenv("ARGUS_M2_TRAJECTORY", raising=False)
    monkeypatch.delenv("AGENT_LOGS_DIR", raising=False)


@pytest.fixture(autouse=True)
def no_sweep_from_the_shell(monkeypatch):
    """M2's unit tests sweep a namespace, read logs or look twice only where a test asks for it."""
    monkeypatch.delenv("ARGUS_M2_SWEEP", raising=False)
    monkeypatch.delenv("ARGUS_M2_SWEEP_LOGS", raising=False)
    monkeypatch.delenv("ARGUS_M2_SECOND_LOOK", raising=False)


@pytest.fixture(autouse=True)
def no_judge_answer_from_the_shell(monkeypatch):
    """M2's unit tests word the top hypothesis for a judge only where a test asks for it."""
    monkeypatch.delenv("ARGUS_M2_JUDGE_ANSWER", raising=False)


@pytest.fixture(autouse=True)
def no_reasoning_switches_from_the_shell(monkeypatch):
    """M2's unit tests turn on balanced scoring, EIG planning, devil's advocate, explain-all and two causes
    only where a test asks."""
    monkeypatch.delenv("ARGUS_M2_BALANCED_SCORING", raising=False)
    monkeypatch.delenv("ARGUS_M2_EIG", raising=False)
    monkeypatch.delenv("ARGUS_M2_DEVILS_ADVOCATE", raising=False)
    monkeypatch.delenv("ARGUS_M2_EXPLAIN_ALL", raising=False)
    monkeypatch.delenv("ARGUS_M2_TWO_CAUSES", raising=False)


@pytest.fixture
def m2_context():
    """Load an M2 context fixture by name: m2_context("cart_addr") -> (SemanticContext, truth dict)."""

    def load(name: str) -> tuple[SemanticContext, dict]:
        data = json.loads((CONTEXTS / f"{name}.json").read_text(encoding="utf-8"))
        return SemanticContext.model_validate(data["context"]), data["truth"]

    return load
