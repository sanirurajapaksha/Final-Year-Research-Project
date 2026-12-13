from dataclasses import fields

import pytest

from argus.diagnosis.core.config import (
    FULL_METHOD,
    PRESET_SWITCH,
    PRESETS,
    TRAJECTORY_SWITCH,
    DiagnosisConfig,
    preset,
)


def _flags(c: DiagnosisConfig) -> dict:
    return {key: getattr(c, key) for key in FULL_METHOD}


def test_defaults_are_full_method():
    c = DiagnosisConfig()
    assert (c.k, c.use_h0, c.use_eig, c.backtracking) == (3, True, True, True)
    assert c.graph_priors == "almanac"
    assert c.params.theta == 0.80


def test_greedy_preset_turns_everything_off():
    c = preset("greedy", namespace="social-network")
    assert c.k == 1 and not (c.use_h0 or c.use_eig or c.backtracking)
    assert c.graph_priors == "off"
    assert c.namespace == "social-network"


def test_a5_hop_preset_only_changes_the_graph_prior():
    assert preset("A5-hop") == DiagnosisConfig(graph_priors="hop")


def test_old_boolean_graph_priors_still_work():
    assert DiagnosisConfig(graph_priors=True).graph_priors == "almanac"
    assert DiagnosisConfig(graph_priors=False).graph_priors == "off"


def test_unknown_graph_priors_fails():
    with pytest.raises(ValueError):
        DiagnosisConfig(graph_priors="hops")


def test_override_wins_over_preset():
    assert preset("greedy", k=2).k == 2


def test_unknown_preset_fails():
    with pytest.raises(KeyError):
        preset("nope")


def test_unset_switch_runs_the_full_method():
    c = DiagnosisConfig(namespace="hotel")
    assert c.preset == "ach_rca" and _flags(c) == FULL_METHOD


@pytest.mark.parametrize("value", ["", "   "])
def test_an_empty_switch_runs_the_full_method(monkeypatch, value):
    monkeypatch.setenv(PRESET_SWITCH, value)
    assert DiagnosisConfig().preset == "ach_rca"


@pytest.mark.parametrize("name", list(PRESETS))
def test_the_switch_picks_the_version_the_agent_builds(monkeypatch, name):
    # The SREGym agent builds DiagnosisConfig(namespace=...) and sets nothing else.
    monkeypatch.setenv(PRESET_SWITCH, f" {name} ")
    c = DiagnosisConfig(namespace="hotel")
    assert c.preset == name and c.namespace == "hotel"
    assert _flags(c) == {**FULL_METHOD, **PRESETS[name]}


def test_a_setting_in_code_wins_over_the_switch(monkeypatch):
    monkeypatch.setenv(PRESET_SWITCH, "greedy")
    c = DiagnosisConfig(k=3, use_h0=True)
    assert (c.k, c.use_h0) == (3, True)  # set here
    assert (c.use_eig, c.backtracking, c.graph_priors) == (False, False, "off")  # from greedy
    assert c.preset == "greedy"


def test_a_preset_named_in_code_ignores_the_switch(monkeypatch):
    monkeypatch.setenv(PRESET_SWITCH, "greedy")
    assert preset("ach_rca").preset == "ach_rca" and _flags(preset("ach_rca")) == FULL_METHOD
    a4 = DiagnosisConfig(preset="A4")
    assert a4.preset == "A4" and _flags(a4) == {**FULL_METHOD, "graph_priors": "off"}


def test_a_typo_in_the_switch_stops_the_run(monkeypatch):
    monkeypatch.setenv(PRESET_SWITCH, "gredy")
    expected = "ARGUS_M2_PRESET must be one of greedy, A2, A3, A4, ach_rca, A5-hop, not 'gredy'"
    with pytest.raises(ValueError, match=expected):
        DiagnosisConfig(namespace="hotel")


def test_a_wrong_name_in_code_fails():
    with pytest.raises(ValueError, match="preset must be one of"):
        DiagnosisConfig(preset="Greedy")  # names are exact


def test_the_version_name_is_for_the_logs_and_not_compared():
    # Same settings, same behaviour: A4 is the full method without the graph prior.
    assert preset("A4") == DiagnosisConfig(graph_priors="off")
    assert (preset("A4").preset, DiagnosisConfig(graph_priors="off").preset) == ("A4", "ach_rca")


def test_presets_only_set_flags_that_default_to_none():
    # The preset fills only what the caller left as None: a preset key with any other default
    # would silently never apply.
    defaults = {f.name: f.default for f in fields(DiagnosisConfig)}
    assert all(defaults[key] is None for key in FULL_METHOD)
    for name, changes in PRESETS.items():
        assert set(changes) <= set(FULL_METHOD), name


# ---------- ARGUS_M2_TRAJECTORY: the step-by-step log ----------


def test_the_trajectory_is_off_unless_switched_on():
    assert DiagnosisConfig().trajectory is False


@pytest.mark.parametrize("value", ["on", "ON", " true ", "1", "yes"])
def test_on_words_turn_the_trajectory_on(monkeypatch, value):
    monkeypatch.setenv(TRAJECTORY_SWITCH, value)
    assert DiagnosisConfig().trajectory is True


@pytest.mark.parametrize("value", ["off", "0", "false", "No", "", "   "])
def test_off_words_and_an_empty_switch_keep_it_off(monkeypatch, value):
    monkeypatch.setenv(TRAJECTORY_SWITCH, value)
    assert DiagnosisConfig().trajectory is False


def test_a_typo_in_the_trajectory_switch_stops_the_run(monkeypatch):
    # A run that silently wrote no log would be lost for the anchoring measures.
    monkeypatch.setenv(TRAJECTORY_SWITCH, "onn")
    with pytest.raises(ValueError, match="ARGUS_M2_TRAJECTORY must be on or off, not 'onn'"):
        DiagnosisConfig(namespace="hotel")


def test_the_trajectory_set_in_code_wins_over_the_switch(monkeypatch):
    monkeypatch.setenv(TRAJECTORY_SWITCH, "on")
    assert DiagnosisConfig(trajectory=False).trajectory is False
    monkeypatch.setenv(TRAJECTORY_SWITCH, "onn")  # not even read
    assert DiagnosisConfig(trajectory=True).trajectory is True


def test_the_trajectory_is_logging_only_and_not_compared():
    assert DiagnosisConfig(trajectory=True) == DiagnosisConfig(trajectory=False)
