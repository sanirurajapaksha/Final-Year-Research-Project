"""ANSWER step (ARGUS_M2_JUDGE_ANSWER): the decided diagnosis, stated the way an RCA judge checks it.

SREGym's judge (rca_checklists.yaml) reads the top hypothesis's root_cause and first evidence lines
against the ground truth, and answers nine yes/no questions in three groups; a run passes at 0.70:
  - where: the component the fault started in, by kind, name and namespace, and not a victim;
  - what: the injected mechanism, with its concrete values (env var, port, selector, image, limit);
  - scope: no other component blamed, and an impact that fits the fault.
So the answer has three parts:
    <Kind> <name> in namespace <ns>: <what is wrong, with its exact values>. Effect: <what it does>.
A node has no namespace, so a node's answer leaves that part out. The effect names no other component:
the judge's own example counts "frontend, cart and recommendation are all failing" as blaming cart and
recommendation, and the ground truths describe the impact without names ("callers observe connection
failures").

The diagnosis is already decided; this step only states it. The LLM may write the mechanism and the
effect, and code checks them: every value in backticks and every number must appear in the reads or in
the cluster's lines about the origin, and no other component may be named outside such a value. If the
LLM is unavailable or a check fails, a template writes them from the hypothesis and the first cluster
line about the origin. The kind comes from code when it can tell, else from the LLM. An unconfirmed
diagnosis says so first. The cluster's lines about the origin lead the evidence, so a judge reads them
next.
"""

import re
import shlex
from dataclasses import dataclass

from pydantic import BaseModel

from argus.diagnosis.core.models import DiagContext, Evidence, HypothesisSpec
from argus.diagnosis.core.readonly import VALUE_FLAGS
from argus.diagnosis.ports.base import LLMClient, LLMUnavailable
from argus.diagnosis.ports.fakes import NoLLM

MAX_WORDS = 70  # the LLM's mechanism and effect together
FACT_LINES = 3  # the cluster's lines about the origin that lead the evidence
UNCONFIRMED = "Unconfirmed best guess: "

# Every way kubectl or a model writes a kind -> the kind an answer names.
KINDS = {
    **dict.fromkeys(("deployment", "deployments", "deploy"), "Deployment"),
    **dict.fromkeys(("statefulset", "statefulsets", "sts"), "StatefulSet"),
    **dict.fromkeys(("daemonset", "daemonsets", "ds"), "DaemonSet"),
    # A Service's endpoints are the Service's: a fault seen there lives in the Service.
    **dict.fromkeys(("service", "services", "svc", "endpoints", "ep"), "Service"),
    **dict.fromkeys(("pod", "pods", "po"), "Pod"),
    **dict.fromkeys(("node", "nodes"), "Node"),
    **dict.fromkeys(("configmap", "configmaps", "cm"), "ConfigMap"),
    **dict.fromkeys(("persistentvolumeclaim", "persistentvolumeclaims", "pvc"), "PersistentVolumeClaim"),
    **dict.fromkeys(("networkpolicy", "networkpolicies", "netpol"), "NetworkPolicy"),
    **dict.fromkeys(("ingress", "ingresses", "ing"), "Ingress"),
}
WORKLOADS = {"Deployment", "StatefulSet", "DaemonSet"}
CLUSTER_KINDS = {"Node", "PersistentVolume", "StorageClass"}  # kinds with no namespace
SERVICE_WORDS = ("selector", "endpoint", "targetport", "target port")  # faults that live in a Service
# A pod's node selector and a network policy's pod selector are not a Service's selector.
OTHER_SELECTORS = re.compile(r"(?:node|pod)\s?selector")

# What a fault does, by the words of its layer and fault (the first match wins). No other component is
# named: only "it", its pods and the requests to it.
EFFECTS = [
    # The fault rules' own wordings (loop/named.py), before the words they contain ("resources", "config").
    (
        ("refuses the login or queries",),
        "it refuses its clients' logins or queries, so the requests that need it fail",
    ),
    (
        ("login or queries to a dependency",),
        "its logins or queries are refused, so the requests that need them fail",
    ),
    (("scaled to 0",), "no pods run it, so every request to it fails"),
    (
        ("bound to a node that doesn't exist",),
        "its pods are stuck on a node that is gone, so requests to it fail",
    ),
    (("can't start",), "its pods can't start, so requests to it fail"),
    (("image", "pull"), "its pods can't start, so requests to it fail"),
    (
        ("taint", "toleration", "schedul", "pending", "affinity", "nodeselector", "node selector", "cordon"),
        "its pods can't be scheduled, so it runs short of capacity and requests to it fail or degrade",
    ),
    (SERVICE_WORDS, "requests sent to it fail with connection errors or timeouts"),
    (
        ("env", "address", "config", "secret", "probe"),
        "it can't work as configured, so requests that need it fail",
    ),
    (
        ("kubelet", "notready", "node not ready", "diskpressure", "memorypressure", "pidpressure"),
        "the pods on it stop being served, so requests to them fail or time out",
    ),
    (("network", "dns", "port"), "requests sent to it fail with connection errors or timeouts"),
    (
        ("oom", "memory", "crash", "restart", "resource", "cpu", "disk", "no space", "storage", "volume"),
        "its pods crash and restart, so requests to it fail or time out",
    ),
]
DEFAULT_EFFECT = "requests that depend on it fail or slow down"

VALUE = re.compile(r"`([^`]+)`")  # an exact value, in backticks
NUMBER = re.compile(r"[\w.:/=-]*\d[\w.:/=-]*")  # a word with a digit: 64Mi, 9999, geo:8083, v1.2
WORDS_WITH_DIGITS = {"k8s", "4xx", "5xx", "ipv4", "ipv6", "http2", "http/2"}  # words, not values
NAME = re.compile(r"[a-z0-9]([-a-z0-9.]*[a-z0-9])?")  # a Kubernetes object name


class AnswerParts(BaseModel):
    """What the LLM writes. Code checks it and puts the answer together."""

    kind: str = ""
    mechanism: str
    effect: str


@dataclass
class Answer:
    text: str  # the top hypothesis's root_cause: what a judge reads first
    facts: list[str]  # the cluster's lines about the origin, which lead the evidence
    source: str  # "llm" or "template"


class AnswerWriter:
    def __init__(self, llm: LLMClient | None = None) -> None:
        self.llm = llm or NoLLM()

    def write(
        self,
        top: HypothesisSpec,
        confirmed: bool,
        evidence: list[Evidence],
        verdicts: dict[str, str],
        ctx: DiagContext,
    ) -> Answer:
        """`evidence`: every read, the fix step's lookups too; `verdicts`: read id -> its verdict on `top`."""
        facts = origin_lines(top.component, ctx)
        kind = origin_kind(top, ctx)
        parts = self._llm_parts(top, kind, confirmed, evidence, verdicts, ctx, facts)
        source = "llm" if parts is not None else "template"
        if parts is None:
            parts = AnswerParts(mechanism=_template_mechanism(top, facts), effect=effect_of(top))
        text = compose(kind or _model_kind(parts.kind), top.component, ctx.namespace, parts)
        return Answer(text=text if confirmed else UNCONFIRMED + text, facts=facts, source=source)

    def _llm_parts(
        self,
        top: HypothesisSpec,
        kind: str,
        confirmed: bool,
        evidence: list[Evidence],
        verdicts: dict[str, str],
        ctx: DiagContext,
        facts: list[str],
    ) -> AnswerParts | None:
        """The LLM's mechanism and effect when they pass the checks; None for the template."""
        if isinstance(self.llm, NoLLM):
            return None
        # The reads about this hypothesis: the ones run for it, and any other read that judged it.
        reads = [e for e in evidence if e.ok and (e.hyp_id == top.id or e.id in verdicts)]
        others = other_components(top.component, ctx)
        diagnosis = [
            f"Origin: {top.component}, in namespace {ctx.namespace}" + (f" (a {kind})" if kind else ""),
            f"Fault ({top.layer}): {top.fault}",
            "The reads confirmed it." if confirmed else "The reads did not confirm it: it is the best guess.",
        ]
        try:
            parts = self.llm.structured(
                "answer",
                AnswerParts,
                diagnosis=diagnosis,
                evidence=[{"id": e.id, "command": e.command, "output": e.output} for e in reads],
                signals=facts,
                others=others,
            )
        except (LLMUnavailable, ValueError):
            return None
        shown = [top.component, ctx.namespace, *facts, *(f"{e.command}\n{e.output}" for e in reads)]
        return parts if usable(parts, shown, others) else None


def usable(parts: AnswerParts, shown: list[str], others: list[str]) -> bool:
    """The LLM's parts pass when they are short, every exact value and number in them is in `shown` (the
    reads and cluster lines it was given), and they name no other component outside an exact value."""
    if not parts.mechanism.strip() or not parts.effect.strip():
        return False
    written = " ".join(f"{parts.mechanism} {parts.effect}".split())
    if len(written.split()) > MAX_WORDS:
        return False
    seen = _plain("\n".join(shown))
    bare = VALUE.sub(" ", written)  # the text outside the exact values
    numbers = [n.strip(".,;:") for n in NUMBER.findall(bare)]
    copied = VALUE.findall(written) + [n for n in numbers if n.lower() not in WORDS_WITH_DIGITS]
    if any(_plain(value) not in seen for value in copied):
        return False  # a value or a number that no read and no cluster line shows
    return not any(_named(name, bare) for name in others)


def origin_lines(component: str, ctx: DiagContext) -> list[str]:
    """The cluster's lines about the origin (the sweep's first, worst first), at most FACT_LINES."""
    return [line for line in ctx.symptoms if line.startswith(f"{component}: ")][:FACT_LINES]


def other_components(origin: str, ctx: DiagContext) -> list[str]:
    """Every other component M2 knows by name: the answer must not name them."""
    names = {c.service for c in ctx.candidates} | set(ctx.node_status) | set(ctx.failing_path)
    names |= set(ctx.kinds) | {line.split(": ", 1)[0] for line in ctx.symptoms if ": " in line}
    return sorted(n for n in names if n != origin and NAME.fullmatch(n))


def origin_kind(top: HypothesisSpec, ctx: DiagContext) -> str:
    """The kind of the faulty object, when code can tell; "" when it can't.

    A selector, endpoint or target-port fault lives in the Service, and so does a fault the test reads
    on a Service or its endpoints. Otherwise the sweep's kind for the workload, else the workload the
    test reads (kubectl get deployment geo), else nothing: a list of pods names no workload.
    """
    kind, name = read_target(top.test)
    words = OTHER_SELECTORS.sub("", f"{top.layer} {top.fault}".lower())
    if any(w in words for w in SERVICE_WORDS) or (kind == "Service" and name in ("", top.component)):
        return "Service"
    if top.component in ctx.kinds:
        return ctx.kinds[top.component]
    return kind if kind in WORKLOADS and name == top.component else ""


def read_target(command: str) -> tuple[str, str]:
    """The kind and name a kubectl read looks at: ("Deployment", "geo") for `kubectl get deployment geo
    -n x`, ("Service", "geo") for `kubectl get endpoints geo`, ("Pod", "") for `kubectl describe pods
    -l app=geo`, and ("", "") when it names no kind."""
    try:
        tokens = shlex.split(command)
    except ValueError:
        return "", ""
    words: list[str] = []
    value_next = False
    for token in tokens[1:]:  # after "kubectl"
        if value_next:
            value_next = False
        elif token.startswith("-"):
            value_next = token in VALUE_FLAGS
        else:
            words.append(token)
    if len(words) < 2:  # a verb, then what it reads
        return "", ""
    resource, _, name = words[1].partition("/")
    kind = KINDS.get(resource.split(",")[0].split(".")[0].lower(), "")
    return kind, name or (words[2] if len(words) > 2 else "")


def effect_of(top: HypothesisSpec) -> str:
    """What the fault does, in words that name no other component."""
    words = f"{top.layer} {top.fault}".lower()
    return next((effect for keys, effect in EFFECTS if any(k in words for k in keys)), DEFAULT_EFFECT)


def compose(kind: str, component: str, namespace: str, parts: AnswerParts) -> str:
    """ "Deployment geo in namespace hotel: <mechanism>. Effect: <effect>." A node has no namespace."""
    where = f"{kind} {component}" if kind else component
    if kind not in CLUSTER_KINDS:
        where += f" in namespace {namespace}"
    return f"{where}: {_sentence(parts.mechanism)} Effect: {_sentence(parts.effect, capital=True)}"


def _template_mechanism(top: HypothesisSpec, facts: list[str]) -> str:
    """The hypothesis's fault, then what the cluster shows about the origin: its exact values. A fault
    rule's guess (loop/named.py) already holds the cluster's line, so it stands alone."""
    if not facts or top.named:
        return top.fault
    return f"{top.fault}; the cluster shows: {facts[0].split(': ', 1)[1]}"


def _model_kind(kind: str) -> str:
    """The LLM's kind, when it is one an answer may name. Never Pod: the origin is named by its
    workload (geo), and a pod's name is not that."""
    named = KINDS.get(kind.strip().lower(), "")
    return "" if named == "Pod" else named


def _sentence(text: str, capital: bool = False) -> str:
    text = " ".join(text.split()).rstrip(".")
    if capital and text:
        text = text[0].upper() + text[1:]
    return f"{text}."


def _plain(text: str) -> str:
    """For comparing values: lower case, no quotes, single spaces, so "targetPort": 9999 in a JSON read
    matches targetPort: 9999 in the answer."""
    return " ".join(text.lower().replace('"', "").replace("'", "").split())


def _named(name: str, text: str) -> bool:
    """`name` stands on its own in `text`: geo is not named in mongodb-geo or geo-db."""
    return re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", text, re.IGNORECASE) is not None
