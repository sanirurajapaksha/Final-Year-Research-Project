"""ARGUS_M4 changes only the run cap: cost is recorded with it on and off."""

import pytest

from argus.integrations.sregym.agent import model_for_m2
from argus.integrations.sregym.runlog import RunLog
from argus.integrations.sregym.switches import read_switches
from argus.orchestration.spend import RoutingLLM


@pytest.mark.parametrize(("m4", "cap"), [("off", None), ("on", 0.5)])
def test_m4_switch_only_sets_the_run_cap(monkeypatch, tmp_path, m4, cap):
    monkeypatch.setenv("ARGUS_M2_USE_LLM", "1")
    monkeypatch.setenv("ARGUS_M4", m4)
    monkeypatch.setenv("ARGUS_M4_RUN_CAP", "0.5")
    monkeypatch.setenv("ARGUS_LLM_API_KEY", "not-a-real-key")

    client = model_for_m2(read_switches(), "some/model", RunLog(tmp_path / "log.jsonl"))

    assert isinstance(client, RoutingLLM)
    assert (client.model, client.run_cap) == ("some/model", cap)


@pytest.mark.parametrize(("m4", "strong"), [("off", ""), ("on", "some/strong")])
def test_the_stronger_model_needs_the_switch_on(monkeypatch, tmp_path, m4, strong):
    monkeypatch.setenv("ARGUS_M2_USE_LLM", "1")
    monkeypatch.setenv("ARGUS_M4", m4)
    monkeypatch.setenv("ARGUS_M4_RUN_CAP", "0.5")
    monkeypatch.setenv("ARGUS_M4_STRONG_MODEL", "openrouter/some/strong")  # LiteLLM form, like --model
    monkeypatch.setenv("ARGUS_LLM_API_KEY", "not-a-real-key")

    client = model_for_m2(read_switches(), "some/model", RunLog(tmp_path / "log.jsonl"))

    assert client.strong_model == strong
