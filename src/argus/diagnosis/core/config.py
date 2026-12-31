"""M2 settings: loop budgets, mechanism flags and the ablation presets (A1-A5).

A preset is one version of M2. ARGUS_M2_PRESET picks the version a run gets (unset: ach_rca, the full
method), so a SREGym run can test any version without changing how the agent builds this config.
A setting passed in code always wins over the preset's, and preset(name) never reads the variable.
"""

import os
from dataclasses import dataclass, field
from typing import Literal

from argus.diagnosis.core.belief import Params

# How the graph prior g(component) is set:
#   off     - not used: every component counts 1.0 in the prior (candidate order is still by weight)
#   almanac - the Almanac's three levels: deepest failing 1.5, rest of the failing path 1.0, others 0.5
#   hop     - graded by hops from the deepest failing service, plus quiet dependencies (context_adapter)
GraphPriors = Literal["off", "almanac", "hop"]

PRESET_SWITCH = "ARGUS_M2_PRESET"  # the environment variable that picks the version of M2
DEFAULT_PRESET = "ach_rca"
TRAJECTORY_SWITCH = "ARGUS_M2_TRAJECTORY"  # on: diagnose() logs every step of the loop to a file
SWEEP_SWITCH = "ARGUS_M2_SWEEP"  # on: diagnose() first reads the namespace and the nodes under it itself
SWEEP_LOGS_SWITCH = "ARGUS_M2_SWEEP_LOGS"  # on: the sweep also reads the errors in each workload's logs
JUDGE_ANSWER_SWITCH = "ARGUS_M2_JUDGE_ANSWER"  # on: the top hypothesis is stated as an RCA judge checks it
BALANCED_SCORING_SWITCH = "ARGUS_M2_BALANCED_SCORING"  # on: mirror-image weights, quoted LLM verdicts
EIG_SWITCH = "ARGUS_M2_EIG"  # on: PLAN runs the most telling read, in the versions whose use_eig is set
DEVILS_ADVOCATE_SWITCH = "ARGUS_M2_DEVILS_ADVOCATE"  # on: before the first stop, a rival's own read runs
SECOND_LOOK_SWITCH = "ARGUS_M2_SECOND_LOOK"  # on: a problem only minutes old is swept again before it counts
EXPLAIN_ALL_SWITCH = "ARGUS_M2_EXPLAIN_ALL"  # on: before the first stop, read what the cause leaves out
TWO_CAUSES_SWITCH = "ARGUS_M2_TWO_CAUSES"  # on: two independent causes, each borne out, are both the answer
FAULT_RULES_SWITCH = "ARGUS_M2_FAULT_RULES"  # on: the rules name the fault the cluster shows, exact values
ON = ("1", "true", "yes", "on")
OFF = ("", "0", "false", "no", "off")

# The full method: each mechanism flag's value unless a preset or the caller changes it.
FULL_METHOD: dict = {
    "k": 3,  # hypotheses per round
    "use_h0": True,
    "use_eig": True,  # PLAN picks the read by information gain (loop/planner.py), with ARGUS_M2_EIG on
    "backtracking": True,
    "graph_priors": "almanac",
}

# Each preset only lists what differs from the full method. use_eig counts only with ARGUS_M2_EIG on:
# without it every version tests the likeliest untested hypothesis first, so A2 and A3 run the same.
PRESETS: dict[str, dict] = {
    "greedy": {"k": 1, "use_h0": False, "use_eig": False, "backtracking": False, "graph_priors": "off"},
    "A2": {"use_eig": False, "backtracking": False, "graph_priors": "off"},
    "A3": {"backtracking": False, "graph_priors": "off"},
    "A4": {"graph_priors": "off"},
    "ach_rca": {},  # A5: everything on, with the Almanac's graph prior
    "A5-hop": {"graph_priors": "hop"},  # A5 with the hop-graded graph prior
}


@dataclass(frozen=True)
class DiagnosisConfig:
    namespace: str = "default"  # not in SemanticContext yet (team question Q1)
    # Which version of M2 this is: a name from PRESETS. None reads ARGUS_M2_PRESET, and is ach_rca when
    # that is unset. The name is for the logs and is not compared: configs with the same settings
    # behave the same. To change version, build a new config with preset(); replace(config, preset=...)
    # changes only the name, because every flag of a built config is already set.
    preset: str | None = field(default=None, compare=False)
    # Hypotheses and loop budgets
    k: int | None = None  # hypotheses per round; None: the preset's
    max_rounds: int = 4
    max_reads: int = 25
    max_rehyp: int = 2
    max_revisions: int = 2  # M3 BLOCKs before giving up on a write
    wall_clock_s: float = 900.0
    max_output_chars: int = 6000  # tool output kept per read
    # Mechanism flags: each one is an ablation switch. None takes the preset's value (FULL_METHOD with
    # the preset's changes); a value passed here wins over it.
    use_h0: bool | None = None
    use_eig: bool | None = None
    backtracking: bool | None = None
    graph_priors: GraphPriors | None = None
    # At most this many hypotheses per component in a round (None: no limit). Spreading tests rival
    # services earlier, but costs a read when the origin really is the cause; Step 10 measures it.
    per_component: int | None = None
    # Who drafts hypotheses: "llm" uses the LLM when one is configured and falls back to the rules
    # (so with no key it behaves exactly like "rules"); "rules" never asks the LLM, for the R-* baselines.
    generator: Literal["llm", "rules"] = "llm"
    # When the reads don't confirm the top hypothesis, still send its fix to M3, labelled TENTATIVE, so
    # the safety layer and M4 run on every incident. None reads ARGUS_M2_TENTATIVE_FIXES (off unless set),
    # so the demo can turn it on without changing how it builds this config. M4 executes whatever M3
    # approves, so keep it off wherever the executor is not a stub.
    tentative_fixes: bool | None = None
    # Write each step of the loop (every grade, the beliefs, who leads) to m2_trajectory.jsonl next to the
    # agent's run log, so a live run can be explained and its anchoring measured. None reads
    # ARGUS_M2_TRAJECTORY (off unless set). Logging only: it never changes the diagnosis, so it is not
    # compared.
    trajectory: bool | None = field(default=None, compare=False)
    # Before drafting, read the namespace and the nodes, volumes and network policies under it (eight
    # reads, loop/sweep.py) and add what is wrong to M1's context, so M2 has facts even when M1 sends
    # none. None reads ARGUS_M2_SWEEP (off unless set). Every version of M2 gets the same sweep, so it is
    # not a preset flag.
    sweep: bool | None = None
    # With the sweep, also read each workload's logs and add their errors, cleaned of secrets and IPs
    # (loop/logs.py). A separate switch because SREGym's run log keeps every read's raw output. None reads
    # ARGUS_M2_SWEEP_LOGS (off unless set). On without the sweep stops the run. Not a preset flag.
    sweep_logs: bool | None = None
    # With the sweep: when some component's every problem began only moments ago (new errors in its logs,
    # pods newly not ready), wait until a passing one (noise, a blip) would be over and sweep again; what
    # is gone by then is past only (loop/second_look.py). Costs up to 3.5 minutes when it waits. None reads
    # ARGUS_M2_SECOND_LOOK (off unless set). On without the sweep stops the run. Not a preset flag.
    second_look: bool | None = None
    # State the top hypothesis the way an RCA judge checks it (loop/answer.py): the kind, name and
    # namespace of the origin, what is wrong with its exact values, and its effect without naming other
    # components. It replaces the report. None reads ARGUS_M2_JUDGE_ANSWER (off unless set). It changes
    # how the answer is written, not which answer, so every version of M2 gets it: not a preset flag.
    judge_answer: bool | None = None
    # Balanced scoring (loop/balance.py): mirror-image verdict multipliers capped at 5 (belief.BALANCED);
    # the LLM argues for and against each hypothesis and quotes the output for every support or refute,
    # or the verdict counts as neutral; it sees the hypotheses in a mixed order; a second read of one
    # place counts less (1/sqrt(n)). None reads ARGUS_M2_BALANCED_SCORING (off unless set). It changes how
    # every version of M2 weighs evidence, so the versions stay comparable: not a preset flag.
    balanced_scoring: bool | None = None
    # PLAN by information gain (loop/planner.py) in the versions whose use_eig is set: run the read that
    # best tells the hypotheses apart instead of the favourite's. None reads ARGUS_M2_EIG (off unless set),
    # so today's runs and the demo keep the old order; use_eig, a preset flag, says which versions use it.
    plan_by_eig: bool | None = None
    # Devil's advocate: before its first stop, M2 runs the test of the strongest rival whose test hasn't
    # run, and stops only if its leader still stands. None reads ARGUS_M2_DEVILS_ADVOCATE (off unless set).
    # Every version of M2 gets it, so its effect is measured on its own: not a preset flag.
    devils_advocate: bool | None = None
    # Explain every symptom: when M2 would stop for the first time but some component failing now is not
    # linked to the cause (loop/coverage.py), it first runs one read aimed at that component, drafting a
    # guess for it if none is left to test. None reads ARGUS_M2_EXPLAIN_ALL (off unless set). Every version
    # of M2 gets it: not a preset flag.
    explain_all: bool | None = None
    # Two causes at once: when the top guess and another one about a component it doesn't explain were
    # each borne out by their own read and together hold most of the belief, M2 stops with both as the
    # answer (loop/two_causes.py). None reads ARGUS_M2_TWO_CAUSES (off unless set). Not a preset flag.
    two_causes: bool | None = None
    # Fault rules: rule mode drafts the faults M1 and the sweep see now (a taint the pods don't tolerate,
    # a deployment scaled to 0, a refused login) with their exact values, instead of the table's generic
    # guesses about those components (loop/named.py). None reads ARGUS_M2_FAULT_RULES (off unless set).
    # Not a preset flag.
    fault_rules: bool | None = None
    params: Params = field(default_factory=Params)

    def __post_init__(self) -> None:
        name = _preset_name(self.preset)
        object.__setattr__(self, "preset", name)
        for key, value in {**FULL_METHOD, **PRESETS[name]}.items():
            if getattr(self, key) is None:  # not set by the caller: the preset decides
                object.__setattr__(self, key, value)
        if self.tentative_fixes is None:
            switch = os.environ.get("ARGUS_M2_TENTATIVE_FIXES", "").strip().lower()
            object.__setattr__(self, "tentative_fixes", switch in ON)
        if self.trajectory is None:
            object.__setattr__(self, "trajectory", _switch_on(TRAJECTORY_SWITCH))
        if self.sweep is None:
            object.__setattr__(self, "sweep", _switch_on(SWEEP_SWITCH))
        if self.sweep_logs is None:
            object.__setattr__(self, "sweep_logs", _switch_on(SWEEP_LOGS_SWITCH))
        if self.sweep_logs and not self.sweep:  # the logs are read by the sweep: alone they'd be lost
            raise ValueError(f"{SWEEP_LOGS_SWITCH} reads logs during the sweep: turn {SWEEP_SWITCH} on too")
        if self.second_look is None:
            object.__setattr__(self, "second_look", _switch_on(SECOND_LOOK_SWITCH))
        if self.second_look and not self.sweep:  # it looks again at what the sweep saw
            raise ValueError(f"{SECOND_LOOK_SWITCH} sweeps a second time: turn {SWEEP_SWITCH} on too")
        if self.judge_answer is None:
            object.__setattr__(self, "judge_answer", _switch_on(JUDGE_ANSWER_SWITCH))
        if self.balanced_scoring is None:
            object.__setattr__(self, "balanced_scoring", _switch_on(BALANCED_SCORING_SWITCH))
        if self.plan_by_eig is None:
            object.__setattr__(self, "plan_by_eig", _switch_on(EIG_SWITCH))
        if self.devils_advocate is None:
            object.__setattr__(self, "devils_advocate", _switch_on(DEVILS_ADVOCATE_SWITCH))
        if self.explain_all is None:
            object.__setattr__(self, "explain_all", _switch_on(EXPLAIN_ALL_SWITCH))
        if self.two_causes is None:
            object.__setattr__(self, "two_causes", _switch_on(TWO_CAUSES_SWITCH))
        if self.fault_rules is None:
            object.__setattr__(self, "fault_rules", _switch_on(FAULT_RULES_SWITCH))
        # Older callers pass True/False: True meant the Almanac's prior, False meant none.
        if self.graph_priors is True:
            object.__setattr__(self, "graph_priors", "almanac")
        elif self.graph_priors is False:
            object.__setattr__(self, "graph_priors", "off")
        if self.generator not in ("llm", "rules"):
            raise ValueError(f"generator must be llm or rules, not {self.generator!r}")
        if self.graph_priors not in ("off", "almanac", "hop"):
            raise ValueError(f"graph_priors must be off, almanac or hop, not {self.graph_priors!r}")


def _preset_name(given: str | None) -> str:
    """The preset named in code, else the one ARGUS_M2_PRESET names, else the full method.

    Any other name stops the run, so a typo never runs the wrong version of M2.
    """
    if given is not None:
        source, name = "preset", given
    else:
        source, name = PRESET_SWITCH, os.environ.get(PRESET_SWITCH, "").strip() or DEFAULT_PRESET
    if name not in PRESETS:
        raise ValueError(f"{source} must be one of {', '.join(PRESETS)}, not {name!r}")
    return name


def _switch_on(name: str) -> bool:
    """An on/off environment variable, off when unset or empty.

    Any other value stops the run, so a typo never silently loses what the switch turns on.
    """
    value = os.environ.get(name, "").strip()
    if value.lower() in ON:
        return True
    if value.lower() in OFF:
        return False
    raise ValueError(f"{name} must be on or off, not {value!r}")


def preset(name: str, **overrides) -> DiagnosisConfig:
    """Build a config from a named preset, e.g. preset("greedy", namespace="social-network").

    The name given here wins over ARGUS_M2_PRESET, and so does each override.
    """
    if name not in PRESETS:
        raise KeyError(f"no preset {name!r}: use one of {', '.join(PRESETS)}")
    return DiagnosisConfig(preset=name, **overrides)
