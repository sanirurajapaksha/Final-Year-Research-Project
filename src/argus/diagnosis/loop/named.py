"""Fault rules (ARGUS_M2_FAULT_RULES): rule mode names the fault the cluster shows, with its exact values.

Without the LLM, RuleGenerator guesses from a short table (generator.SIGNATURES): an address env var, a
Service with no ready pods, a full disk, a crash loop. When M1 or the sweep has already seen what is
wrong, those guesses only test its symptoms: geo has no ready endpoints because no node takes its pods,
and M2 would answer "Service selects no ready pods". So when one of these problems is seen now, the
rules draft it as the hypothesis, with the cluster's own values in its fault, and a read that shows it:

    seen now (signal)                        layer                  read
    no node takes its pods (placement)       resources              its FailedScheduling events
    its pods are bound to a missing node     resources              kubectl get node <node>
    its pods can't start (image, config)     code / app-config      kubectl get pods
    scaled to 0 replicas                     resources              kubectl get <kind> <name>
    a database's refused login, logged       dependency             the logs of who logged it

A login fault quotes the refused line in backticks, as an exact value, and names the client only
inside it: M2's answer names no other component outside an exact value (loop/answer.py), and a
judge reads "refuses geo's login" as blaming geo too.

Such a hypothesis explains its component, and a login one also the component that logged it: the
table's generic guesses about those components are not drafted (they would only test its symptoms,
and a second true guess about the same component splits the belief so that neither stops the loop).
Limit: if its read refutes it, those generic guesses don't come back.

Words like "login failed", "invalid password" or "401 Unauthorized" are not enough for a login fault: an
app logs them too, when a customer mistypes a password. The line must also show that a database is meant
(DATABASE_MEANT), unless the database logged it itself. Limit: a real refusal whose line shows no such sign
("login failed" alone) is left to the generic guesses.

A refused login is blamed on the datastore it was refused by, when M2 can tell which one: a datastore
named in the line, else the one the client calls in M1's graph, else the one whose name shares a word
with the client's (mongodb-geo for geo), each narrowed by the kind of database the line's wording
points at (MongoDB's "not authorized on", MySQL's "Access denied for user"). Otherwise the client is
blamed. SREGym blames the database for its MongoDB, MariaDB and Redis login faults (revoke_auth_mongodb,
for example, names mongodb-geo). It blames the client in its Saleor role faults and its rotated-password
faults, which this rule gets wrong.

Only hypotheses these rules drafted carry `named`, and only those are judged by `verdict` here, so an
LLM's guess with the same read is still judged by RuleScorer's usual rules.
"""

import re

from argus.diagnosis.core.models import DiagContext, HypothesisSpec
from argus.diagnosis.prompts import clean

FAULT_CHARS = 240  # the cluster's text in a fault: enough for a taint, an image or a log line
QUOTE_CHARS = 160  # the refused log line in a login fault, inside its backticks
COUNT = re.compile(r"\s*\(x\d+(?:, last [^()]*)?\)\s*$")  # the sweep's " (x37, last 12s ago)"

PLACEMENT = {
    "untolerated_taint",
    "node_selector_mismatch",
    "node_affinity_mismatch",
    "too_big_for_nodes",
    "nodes_cordoned",
    "nodes_not_ready",
}
# A pod state that keeps every container from starting, and the layer its cause lives in.
CANT_START = {
    "ImagePullBackOff": "code",
    "ErrImagePull": "code",
    "InvalidImageName": "code",
    "CreateContainerConfigError": "app-config",
    "CreateContainerError": "app-config",
}
LOG_SOURCES = ("log", "span")  # where a refused login is logged; not a pod event's pull error

# A refused login or a missing permission. Some of these words are only a database's, others are anyone's:
# DATABASE_MEANT tells them apart. A file's "permission denied" is not one: only the database's
# "permission denied for table ...".
LOGIN_REFUSED = re.compile(
    r"(?i)(?<![\w-])(?:not authorized|unauthorized|authentication failed|authentication required"
    r"|requires authentication|auth failed|access denied|invalid credentials|invalid password"
    r"|login failed|noauth|wrongpass|command denied|insecure transport|no pg_hba\.conf entry"
    r"|password authentication failed"
    r"|permission denied for (?:table|relation|schema|database|sequence|function))(?![\w-])"
)
STORES = r"mongo|mysql|maria|postgres|redis|valkey|memcache|cassandra|couch"
# A sign that a refusal is a database's, not the app turning away a customer's wrong password or an API's
# 401. The word "database" alone is no sign: "login failed: user bob is not in the database".
DATABASE_MEANT = re.compile(
    rf"(?i){STORES}"  # a product, its driver or its address: pymongo, redis-cart:6379
    r"|(?<![a-z])(?:sql|sqlstate|psql|sasl|scram)(?![a-z])"  # how a client talks to one
    r"|[-_]db(?![a-z])|(?<![a-z])db[-.:]\w"  # geo-db, orders_db, db.go:39, db.Find
    r"|not authorized on \S+ to execute|command \w+ requires authentication"  # MongoDB's own words
    r"|access denied for user \S*['\"]@|command denied to user|insecure transport"  # MySQL's: 'bob'@'host'
    r"|pg_hba|password authentication failed"  # PostgreSQL's
    r"|permission denied for (?:table|relation|schema|database|sequence|function)"
    r"|noauth|wrongpass"  # Redis's
)
# The kind of database a refusal's wording points at, and the names that kind's servers go by.
KIND_HINTS = [
    ("mongo", re.compile(r"(?i)mongo|not authorized on|requires authentication|\(Unauthorized\)")),
    ("mysql", re.compile(r"(?i)mysql|maria|access denied for user|command denied to user|secure.transport")),
    (
        "postgres",
        re.compile(r"(?i)postgres|pg_hba|psql|password authentication failed|permission denied for"),
    ),
    ("redis", re.compile(r"(?i)redis|noauth|wrongpass")),
]
KIND_NAMES = {
    "mongo": re.compile(r"mongo"),
    "mysql": re.compile(r"mysql|maria"),
    "postgres": re.compile(r"postgres|(?:^|-)pg(?:$|-)"),
    "redis": re.compile(r"redis|valkey"),
}
DATASTORE = re.compile(rf"{STORES}|(?:^|-)db(?:$|-)")
# Words in a workload's name that say nothing about which service it is.
GENERIC_WORDS = {
    "api", "app", "backend", "cache", "db", "default", "deployment", "frontend", "main", "primary",
    "queue", "server", "service", "short", "long", "subchart", "svc", "web", "worker",
}  # fmt: skip
LOG_KINDS = {"Deployment": "deployment", "StatefulSet": "statefulset", "DaemonSet": "daemonset"}
NOW_HEAD = re.compile(r"^[^:;]{0,60}\bnow: ")  # "ImagePullBackOff now: ...", "error in its logs now: ..."
MISSING_NODE = re.compile(r"bound to node ([a-z0-9]([-a-z0-9.]*[a-z0-9])?), which does not exist")
NOT_FOUND = re.compile(r"(?i)\(NotFound\)|\bnot found\b")

PLACEMENT_TEST = "kubectl get events -n {ns} --field-selector reason=FailedScheduling"
NODE_TEST = "kubectl get node {node}"
PODS_TEST = "kubectl get pods -n {ns}"
REPLICAS_TEST = "kubectl get {kind} {svc} -n {ns}"
LOGIN_TEST = "kubectl logs {kind}/{svc} -n {ns} --tail=200"


def named_hypotheses(ctx: DiagContext, confidence: float) -> list[HypothesisSpec]:
    """One hypothesis per problem seen now that these rules can name, in the order of ctx.signals. Each
    lists in `explains` the components whose generic guesses it replaces."""
    found: list[HypothesisSpec] = []
    for component, signals in ctx.signals.items():
        for source, name, evidence in signals:
            named = _named(component, source, name, evidence, ctx, confidence)
            if named is not None:
                found.append(named)
    return found


def _named(
    component: str, source: str, name: str, evidence: str, ctx: DiagContext, confidence: float
) -> HypothesisSpec | None:
    ns, detail = ctx.namespace, _detail(evidence)
    kind = LOG_KINDS.get(ctx.kinds.get(component, "Deployment"), "deployment")
    rule = {"component": component, "confidence": confidence, "explains": [component]}
    if name in PLACEMENT:
        spec = _spec(
            **rule,
            layer="resources",
            fault=f"pods can't be scheduled ({name}): {detail}",
            test=PLACEMENT_TEST.format(ns=ns),
            expected="FailedScheduling events for its pods, saying why no node takes them",
            named="placement",
        )
    elif name == "NodeNotFound" and (missing := MISSING_NODE.search(evidence)):
        spec = _spec(
            **rule,
            layer="resources",
            fault=f"its pods are bound to a node that doesn't exist: {detail}",
            test=NODE_TEST.format(node=missing.group(1)),
            expected=f"node {missing.group(1)} is not found",
            named="missing-node",
        )
    elif name in CANT_START:
        spec = _spec(
            **rule,
            layer=CANT_START[name],
            fault=f"its pods can't start ({name}): {detail}",
            test=PODS_TEST.format(ns=ns),
            expected=f"its pods' STATUS is {name}",
            named="cant-start",
        )
    elif name == "scaled_to_zero":
        spec = _spec(
            **rule,
            layer="resources",
            fault=f"scaled to 0 replicas: {detail}",
            test=REPLICAS_TEST.format(kind=kind, svc=component, ns=ns),
            expected="READY 0/0",
            named="scaled-to-zero",
        )
    elif source in LOG_SOURCES and (refused := _refusal(component, detail)):
        detail = refused
        blamed = datastore(component, detail, ctx)
        quote = _quoted(COUNT.sub("", detail))
        if blamed != component:
            # The client is named only inside the quote: M2's answer blames no other component.
            fault = f"refuses the login or queries of its clients; one logs {quote}"
        else:
            fault = f"its login or queries to a dependency are refused: {quote}"
        spec = _spec(
            component=blamed,
            confidence=confidence,
            layer="dependency",
            fault=fault,
            test=LOGIN_TEST.format(kind=kind, svc=component, ns=ns),
            expected=f"the refused login or permission in {component}'s logs",
            named="login",
            explains=list(dict.fromkeys([blamed, component])),
        )
    else:
        return None
    return spec


def _spec(
    component: str,
    layer: str,
    fault: str,
    test: str,
    expected: str,
    confidence: float,
    named: str,
    explains: list[str],
) -> HypothesisSpec:
    return HypothesisSpec(
        component=component,
        layer=layer,
        fault=clean(fault, FAULT_CHARS),
        test=test,
        expected=expected,
        confidence=confidence,
        named=named,
        explains=explains,
    )


def _detail(evidence: str) -> str:
    """The evidence without its leading "<state> now: ", which the fault already says in words."""
    return NOW_HEAD.sub("", evidence, count=1)


def _quoted(line: str) -> str:
    """A log line as an exact value: secrets redacted, in backticks (it keeps none of its own), and cut
    short outside them."""
    line = clean(line, 10_000).replace("`", "'")
    if len(line) <= QUOTE_CHARS:
        return f"`{line}`"
    return f"`{line[:QUOTE_CHARS]}` [truncated]"


# ---------- which datastore refused a login ----------


def refused_by_database(logger: str, line: str) -> bool:
    """Whether `line`, logged by `logger`, says a database refused a login or a query. A customer's wrong
    password and an API's 401 use the same words, so the line must show that a database is meant, unless
    the logger is one."""
    if not LOGIN_REFUSED.search(line):
        return False
    return is_datastore(logger) or DATABASE_MEANT.search(line) is not None


def _refusal(logger: str, detail: str) -> str | None:
    """The first of a log finding's errors ("; also: " between them) that is a database's refusal."""
    return next((part for part in detail.split("; also: ") if refused_by_database(logger, part)), None)


def datastore(client: str, line: str, ctx: DiagContext) -> str:
    """The datastore that refused `client`'s login in `line`; the client itself when M2 can't tell."""
    if is_datastore(client):
        return client  # the database logged the refusal itself
    hint = next((kind for kind, words in KIND_HINTS if words.search(line)), None)
    known = list(dict.fromkeys(c.service for c in ctx.candidates))
    pools = [
        [n for n in known if re.search(rf"(?<![\w-]){re.escape(n)}(?![\w-])", line)],  # named in the line
        [callee for caller, callee in ctx.links if caller == client],  # whom it calls, in M1's graph
        [n for n in known if _words(n) & _words(client)],  # a name that shares a word with the client's
    ]
    for pool in pools:
        stores = [
            n
            for n in dict.fromkeys(pool)
            if n != client and is_datastore(n) and (hint is None or KIND_NAMES[hint].search(n))
        ]
        if len(stores) == 1:
            return stores[0]
        if stores:
            return client  # more than one could be it: blame the one that logged it
    return client


def is_datastore(name: str) -> bool:
    return DATASTORE.search(name.lower()) is not None


def _words(name: str) -> set[str]:
    """The words of a workload name that can tell it apart: geo in mongodb-geo, frappe in frappe-worker.
    A store's kind word (mongodb) never matches a client's: a client named with one counts as the store."""
    return {w for w in re.split(r"[-_.]", name.lower()) if w and w not in GENERIC_WORDS}


# ---------- judging the reads ----------


def verdict(hyp: HypothesisSpec, output: str, ok: bool) -> str | None:
    """The verdict on a read these rules chose; None for any other hypothesis (RuleScorer's own rules)."""
    judge = JUDGES.get(hyp.named)
    return judge(hyp, output, ok) if judge is not None else None


def _scheduling(hyp: HypothesisSpec, output: str, ok: bool) -> str:
    """FailedScheduling events: one about its pods bears the hypothesis out. None at all only weakly
    refutes it: the pods may be placed by now, or the events expired (after an hour, by default)."""
    if not ok:
        return "neutral"
    for line in output.splitlines():
        if "FailedScheduling" in line and any(
            _pod_of(hyp.component, w.removeprefix("pod/")) for w in line.split()
        ):
            return "strong-support"
    return "weak-refute"


def _node_missing(hyp: HypothesisSpec, output: str, ok: bool) -> str:
    """`kubectl get node <node>`: not found bears the hypothesis out, a row for the node refutes it."""
    node = hyp.test.split()[-1]
    if NOT_FOUND.search(output) and node in output:
        return "strong-support"
    if ok and any(line.split()[:1] == [node] for line in output.splitlines()):
        return "strong-refute"
    return "neutral"


def _cant_start(hyp: HypothesisSpec, output: str, ok: bool) -> str:
    """`kubectl get pods`: a pod of the component in a can't-start state bears it out; all of its pods
    running and ready refute it. No pod of it in the list says nothing."""
    if not ok:
        return "neutral"
    rows = [
        cols
        for cols in (line.split() for line in output.splitlines())
        if cols and _pod_of(hyp.component, cols[0])
    ]
    if not rows:
        return "neutral"
    if any(len(cols) > 2 and any(state in cols[2] for state in CANT_START) for cols in rows):
        return "strong-support"
    if all(len(cols) > 2 and cols[2] == "Running" and _all_ready(cols[1]) for cols in rows):
        return "strong-refute"
    return "neutral"


def _scaled(hyp: HypothesisSpec, output: str, ok: bool) -> str:
    """`kubectl get deployment <name>`: READY x/0 bears it out, x/N with N above 0 refutes it."""
    name = hyp.test.split()[3]
    for cols in (line.split() for line in output.splitlines()):
        if len(cols) > 1 and cols[0] == name and "/" in cols[1]:
            wanted = cols[1].split("/", 1)[1]
            if wanted == "0":
                return "strong-support"
            if wanted.isdecimal():
                return "strong-refute"
    return "neutral"


def _refused(hyp: HypothesisSpec, output: str, ok: bool) -> str:
    """The logs of the component that logged the refusal: still refused bears it out. Logs without one
    only weakly refute it, since the last 200 lines may have cut it off."""
    if not ok:
        return "neutral"
    logger = hyp.explains[-1]  # [the blamed database, who logged it], or the one that is both
    if any(refused_by_database(logger, line) for line in output.splitlines()):
        return "strong-support"
    return "weak-refute" if output.strip() else "neutral"


JUDGES = {
    "placement": _scheduling,
    "missing-node": _node_missing,
    "cant-start": _cant_start,
    "scaled-to-zero": _scaled,
    "login": _refused,
}


def _pod_of(workload: str, pod: str) -> bool:
    """Whether `pod` is one of the workload's pods: <deployment>-<hash>-<id>, <statefulset>-<n>, or a
    daemonset's or job's <name>-<id>. geo's pods are not mongodb-geo's, and not geo-db's."""
    w = re.escape(workload)
    return re.fullmatch(rf"{w}-(?:[a-z0-9]{{6,10}}-[a-z0-9]{{5}}|[a-z0-9]{{5}}|\d+)", pod) is not None


def _all_ready(ready: str) -> bool:
    have, _, want = ready.partition("/")
    return have.isdecimal() and have == want  # a pod has at least one container, so never 0/0
