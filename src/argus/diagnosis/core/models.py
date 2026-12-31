"""M2's internal data. Only service.py converts these to the shared contracts."""

from typing import Literal

from pydantic import BaseModel, Field

# The LLM picks one of these words; belief.LAMBDA turns it into a number. It never gives a probability.
Verdict = Literal["strong-support", "weak-support", "neutral", "weak-refute", "strong-refute"]


Role = Literal["origin", "upstream", "quiet-dependency", "top-signals", "has-signals", "other"]


class Candidate(BaseModel):
    """A component that could hold the root cause, with its graph prior g(component).

    `role` and `hops` say why it is suspected, so the LLM prompt and the report can explain the weight:
    origin = deepest failing service (hops 0), upstream = a caller on the failing path (hops up from
    the origin, None if the walk can't reach it), quiet-dependency = something the origin calls or
    names in its errors that reports nothing itself (hops 1). Without a graph: top-signals / has-signals.
    """

    service: str
    weight: float = 1.0  # see context_adapter: the "almanac" or "hop" scheme
    role: Role = "other"
    hops: int | None = None


class Repair(BaseModel):
    """A write that undoes what M2's sweep saw, built from the cluster's own values (loop/repairs.py)."""

    command: str
    checked: bool  # M3 has a rule for this shape of command; False: it is handed to a person
    why: str


class DiagContext(BaseModel):
    """What M2 diagnoses from, adapted out of M1's SemanticContext."""

    namespace: str
    candidates: list[Candidate] = []
    symptoms: list[str] = []
    failing_path: list[str] = []
    node_status: dict[str, str] = {}  # M1's k8s status per service, e.g. "Running", "CrashLoopBackOff"
    notes: str = ""  # M1's notes, e.g. why the context is empty
    # component -> Deployment, StatefulSet or DaemonSet (or Node, NetworkPolicy), when M2's sweep ran
    kinds: dict[str, str] = {}
    # component -> the write that undoes what the sweep saw on it, when the sweep knows one
    repairs: dict[str, Repair] = {}
    # What a cause must explain (loop/coverage.py): the components failing now, each with its problems
    # as (source, text), where source is M1's signal source (k8s, log, metric, trace); and who calls whom
    # (caller, callee), from M1's graph and from errors that name a crashing service.
    failing: list[str] = []
    problems: dict[str, list[tuple[str, str]]] = {}
    links: list[tuple[str, str]] = []
    # Every signal M1 and the sweep kept, per component, as (source, name, evidence): what the fault rules
    # (loop/named.py, ARGUS_M2_FAULT_RULES) name a fault from, e.g. ("k8s", "untolerated_taint", "...").
    signals: dict[str, list[tuple[str, str, str]]] = {}


class HypothesisSpec(BaseModel):
    """One rival explanation plus the read that can confirm or refute it."""

    id: str = ""  # set by M2 (H1, H2, ...), never taken from the LLM
    component: str
    layer: str  # e.g. "k8s-network", "app-config", "resources"
    fault: str
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    test: str  # one kubectl read; must pass is_read_only
    expected: str = ""  # what the test shows if this hypothesis is true
    source: Literal["rules", "llm"] = "rules"  # who drafted it, for the report and the experiments
    # Which fault rule drafted it from what the cluster shows (loop/named.py): placement, missing-node,
    # cant-start, scaled-to-zero or login; "" for every other hypothesis. Only these rules set it.
    named: str = ""
    # The components such a hypothesis accounts for: its own, and for a refused login also the client that
    # logged it. Its graph prior is the highest of theirs, since the evidence came from them; [] otherwise.
    explains: list[str] = []

    def label(self) -> str:
        return f"{self.component} [{self.layer}] {self.fault}"


class Evidence(BaseModel):
    """The result of one executed read, cited as E1, E2, ..."""

    id: str
    hyp_id: str
    command: str
    output: str
    ok: bool


class DiagnosisReport(BaseModel):
    """Run details with no contract field yet (team question Q4); used by experiments."""

    stop_reason: str = ""
    low_confidence: bool = False
    report_text: str = ""  # the REPORT step's plain-words note (loop/report.py)
    report_source: str = ""  # "llm" or "template"
    usage: dict[str, int] = {}
