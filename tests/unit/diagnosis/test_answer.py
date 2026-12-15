"""ANSWER: the decided diagnosis stated the way an RCA judge checks it (ARGUS_M2_JUDGE_ANSWER)."""

import json
from datetime import UTC, datetime

import pytest

from argus.contracts import SemanticContext
from argus.diagnosis.core.config import JUDGE_ANSWER_SWITCH, DiagnosisConfig
from argus.diagnosis.core.models import Candidate, DiagContext, Evidence, HypothesisSpec
from argus.diagnosis.loop import sweep
from argus.diagnosis.loop.answer import UNCONFIRMED, AnswerWriter, effect_of, origin_kind, read_target
from argus.diagnosis.loop.sweep import READS
from argus.diagnosis.ports.fakes import FakeLLM, FakeReadExecutor
from argus.diagnosis.service import diagnose, diagnose_report

NS = "hotel"
NOW = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)
GEO_LINE = (
    "geo: CrashLoopBackOff now: 1/1 pods not ready; 5 restarts, last 40s ago; "
    "last exit OOMKilled (exit 137, memory limit 64Mi)"
)
# The template's answer for geo's OOM kill, once the sweep has told M2 that geo is a Deployment.
TEMPLATE_ANSWER = (
    "Deployment geo in namespace hotel: container OOMKilled or crash-looping; the cluster shows: "
    "CrashLoopBackOff now: 1/1 pods not ready; 5 restarts, last 40s ago; last exit OOMKilled "
    "(exit 137, memory limit 64Mi). Effect: Its pods crash and restart, so requests to it fail or "
    "time out."
)
OOM = HypothesisSpec(
    id="H1",
    component="geo",
    layer="resources",
    fault="container OOMKilled or crash-looping",
    test="kubectl describe pods -n hotel -l app=geo",
    expected="Last State: Terminated (OOMKilled) or CrashLoopBackOff",
)
DESCRIBE = Evidence(
    id="E1",
    hyp_id="H1",
    command=OOM.test,
    output="Last State:  Terminated\n  Reason:  OOMKilled\n  Exit Code:  137\n  Limits:\n    memory:  64Mi",
    ok=True,
)


def context(*lines: str, kinds: dict | None = None) -> DiagContext:
    """geo is the suspect; frontend, search and user are other components of the namespace."""
    return DiagContext(
        namespace=NS,
        candidates=[Candidate(service="geo"), Candidate(service="frontend"), Candidate(service="search")],
        symptoms=list(lines),
        node_status={"geo": "CrashLoopBackOff", "frontend": "Running", "user": "Running"},
        kinds=kinds or {},
    )


def model(mechanism: str, effect: str = "callers' requests to it fail while it restarts", kind: str = ""):
    return FakeLLM({"answer": [{"kind": kind, "mechanism": mechanism, "effect": effect}]})


def judge_reads(top) -> list[str]:
    """What the SREGym agent sends the judge (diagnosis_text in integrations/sregym/agent.py): the top
    hypothesis's root_cause, then its first 5 evidence lines."""
    return [top.root_cause, *top.evidence[:5]]


# ---------- the template: no model, or the model's text failed a check ----------


def test_the_template_names_where_what_with_the_clusters_values_and_a_generic_effect():
    ctx = context(GEO_LINE, "frontend: log_error (geo unavailable)", kinds={"geo": "Deployment"})
    answer = AnswerWriter().write(OOM, True, [DESCRIBE], {"E1": "strong-support"}, ctx)
    assert answer.source == "template"
    assert answer.text == TEMPLATE_ANSWER
    assert answer.facts == [GEO_LINE]  # only the origin's lines: frontend's is about a victim


def test_a_selector_fault_is_the_services_even_where_a_deployment_has_the_same_name():
    spec = HypothesisSpec(
        id="H1",
        component="frontend",
        layer="k8s-network",
        fault="Service selects no ready pods",
        test="kubectl get endpoints frontend -n hotel",
    )
    line = (
        "frontend: no endpoints now: the service selects app=frontned, which no pod has "
        "(closest: app=frontend)"
    )
    answer = AnswerWriter().write(spec, True, [], {}, context(line, kinds={"frontend": "Deployment"}))
    assert answer.text.startswith("Service frontend in namespace hotel: Service selects no ready pods; ")
    assert "app=frontned" in answer.text
    assert answer.text.endswith("Effect: Requests sent to it fail with connection errors or timeouts.")


def test_the_kind_comes_from_the_sweep_else_from_the_workload_the_test_reads_else_none():
    assert (
        AnswerWriter()
        .write(OOM, True, [], {}, context(kinds={"geo": "StatefulSet"}))
        .text.startswith("StatefulSet geo in namespace hotel: ")
    )
    env = OOM.model_copy(
        update={
            "layer": "app-config",
            "fault": "missing or wrong dependency address env var",
            "test": "kubectl get deployment geo -n hotel -o json",
        }
    )
    assert (
        AnswerWriter()
        .write(env, True, [], {}, context())
        .text.startswith("Deployment geo in namespace hotel: ")
    )
    # A list of pods names no workload, and nothing else says what geo is: no kind rather than a guess.
    assert AnswerWriter().write(OOM, True, [], {}, context()).text.startswith("geo in namespace hotel: ")


@pytest.mark.parametrize(
    ("command", "target"),
    [
        ("kubectl get deployment geo -n hotel -o json", ("Deployment", "geo")),
        ("kubectl -n hotel get svc/frontend", ("Service", "frontend")),
        ("kubectl get endpoints frontend -n hotel", ("Service", "frontend")),
        ("kubectl logs deployment/geo -n hotel --previous --tail=50", ("Deployment", "geo")),
        ("kubectl describe pods -n hotel -l app=geo", ("Pod", "")),
        ("kubectl get events -n hotel", ("", "")),
        ("kubectl get 'unclosed", ("", "")),
    ],
)
def test_read_target_finds_the_kind_and_name_a_read_looks_at(command, target):
    assert read_target(command) == target


def fault(
    component: str, words: str, test: str = "kubectl describe pods -n hotel -l app=geo"
) -> HypothesisSpec:
    return HypothesisSpec(id="H1", component=component, layer="k8s", fault=words, test=test)


def test_a_nodes_answer_names_no_namespace():
    line = (
        "kind-worker: node NotReady now: Kubelet stopped posting node status (NodeStatusUnknown); "
        "it runs 1 of this namespace's pods (geo)"
    )
    spec = fault("kind-worker", "node NotReady: kubelet stopped", "kubectl describe node kind-worker")
    ctx = context(line, kinds={"kind-worker": "Node", "geo": "Deployment"})
    text = AnswerWriter().write(spec, True, [], {}, ctx).text
    assert text.startswith(
        "Node kind-worker: node NotReady: kubelet stopped; the cluster shows: node NotReady now"
    )
    assert "namespace hotel" not in text
    assert text.endswith("Effect: The pods on it stop being served, so requests to them fail or time out.")


@pytest.mark.parametrize(
    "words",
    [
        "nodeSelector disktype=ssd matches no node",
        "network policy deny-geo: its podSelector app=geo blocks all incoming traffic",
    ],
)
def test_a_node_or_pod_selector_is_not_a_services_selector(words):
    assert origin_kind(fault("geo", words), context(kinds={"geo": "Deployment"})) == "Deployment"
    assert origin_kind(fault("geo", "Service selector app=geo matches no pod"), context()) == "Service"


@pytest.mark.parametrize(
    ("words", "effect"),
    [
        ("node kind-worker NotReady: kubelet stopped", "the pods on it stop being served"),
        ("node has DiskPressure", "the pods on it stop being served"),
        ("nodeSelector disktype=ssd matches no node", "its pods can't be scheduled"),
        ("node kind-worker cordoned", "its pods can't be scheduled"),
        ("container OOMKilled under memory pressure", "its pods crash and restart"),
    ],
)
def test_a_faults_effect_fits_faults_below_the_app(words, effect):
    assert effect_of(fault("geo", words)).startswith(effect)


def test_an_unconfirmed_diagnosis_says_so_first():
    assert (
        AnswerWriter()
        .write(OOM, False, [DESCRIBE], {}, context(GEO_LINE))
        .text.startswith(UNCONFIRMED + "geo in namespace hotel: ")
    )
    llm = model("its container is OOMKilled at its memory limit `64Mi`")
    assert (
        AnswerWriter(llm)
        .write(OOM, False, [DESCRIBE], {}, context(GEO_LINE))
        .text.startswith("Unconfirmed best guess: geo in namespace hotel: its container")
    )


# ---------- the model's wording, and the checks it must pass ----------


def test_the_models_wording_is_used_when_its_values_come_from_the_reads():
    llm = model(
        "its memory limit `64Mi` is too low, so its container is OOMKilled (exit code 137)", kind="Pod"
    )
    ctx = context(GEO_LINE, kinds={"geo": "Deployment"})
    answer = AnswerWriter(llm).write(OOM, True, [DESCRIBE], {"E1": "strong-support"}, ctx)
    assert answer.source == "llm"
    assert answer.text == (
        "Deployment geo in namespace hotel: its memory limit `64Mi` is too low, so its container is "
        "OOMKilled (exit code 137). Effect: Callers' requests to it fail while it restarts."
    )  # the kind is code's: the model's "Pod" is not the name of the origin
    task, prompt = llm.prompts[0]
    assert task == "answer" and prompt["signals"] == [GEO_LINE]
    assert prompt["others"] == ["frontend", "search", "user"]


@pytest.mark.parametrize(
    ("models_kind", "sweeps_kind", "named"),
    [
        ("StatefulSet", None, "StatefulSet geo"),  # code can't tell, so the model's kind
        ("Pod", None, "geo"),  # never a pod: the origin is named by its workload, not by one of its pods
        ("Gadget", None, "geo"),  # not a kind
        ("StatefulSet", "Deployment", "Deployment geo"),  # code can tell: code's kind wins
    ],
)
def test_the_models_kind_fills_in_only_where_code_cant_tell(models_kind, sweeps_kind, named):
    llm = model("its container is OOMKilled at its memory limit `64Mi`", kind=models_kind)
    ctx = context(GEO_LINE, kinds={"geo": sweeps_kind} if sweeps_kind else None)
    answer = AnswerWriter(llm).write(OOM, True, [DESCRIBE], {}, ctx)
    assert answer.source == "llm" and answer.text.startswith(f"{named} in namespace hotel: its container")


def test_the_model_sees_only_the_reads_about_the_hypothesis_that_returned_something():
    other = Evidence(
        id="E2", hyp_id="H2", command="kubectl get endpoints search -n hotel", output="x", ok=True
    )
    failed = Evidence(id="E3", hyp_id="H1", command=OOM.test, output="unavailable", ok=False)
    judged = Evidence(id="E4", hyp_id="H2", command="kubectl get pods -n hotel", output="geo 0/1", ok=True)
    llm = model("its container is OOMKilled at its memory limit `64Mi`")
    verdicts = {"E1": "strong-support", "E4": "weak-support"}
    AnswerWriter(llm).write(OOM, True, [DESCRIBE, other, failed, judged], verdicts, context(GEO_LINE))
    assert [e["id"] for e in llm.prompts[0][1]["evidence"]] == ["E1", "E4"]


@pytest.mark.parametrize(
    ("mechanism", "effect"),
    [
        ("its memory limit `128Mi` is too low", "callers see errors"),  # a value no read shows
        ("it was OOMKilled 12 times", "callers see errors"),  # a number no read shows: it restarted 5 times
        ("its memory limit `64Mi` is too low", "frontend requests to it fail"),  # blames a victim
        ("its memory limit `64Mi` is too low", "search results fail"),  # another component, as a plain word
        (
            "its memory limit `64Mi` is too low for mongodb-geo traffic",
            "callers see errors",
        ),  # not in a value
        ("its memory limit `64Mi` is too low", " "),  # no effect
        (" ".join(["its memory limit `64Mi` is too low"] * 12), "callers see errors"),  # too long
    ],
)
def test_a_model_answer_that_fails_a_check_gives_way_to_the_template(mechanism, effect):
    ctx = context(GEO_LINE, kinds={"mongodb-geo": "Deployment"})
    answer = AnswerWriter(model(mechanism, effect)).write(OOM, True, [DESCRIBE], {}, ctx)
    assert answer.source == "template"
    assert answer.text.startswith("geo in namespace hotel: container OOMKilled or crash-looping; the cluster")


def test_another_component_may_appear_inside_a_value_the_reads_show():
    spec = OOM.model_copy(
        update={
            "layer": "app-config",
            "fault": "wrong MONGO_ADDR",
            "test": "kubectl get deployment geo -n hotel",
        }
    )
    read = Evidence(
        id="E1",
        hyp_id="H1",
        command=spec.test,
        output='{"name": "MONGO_ADDR", "value": "mongodb-geo:27018"}',
        ok=True,
    )
    llm = model("its `MONGO_ADDR` env var points to `mongodb-geo:27018`", effect="callers' requests fail")
    answer = AnswerWriter(llm).write(spec, True, [read], {}, context(kinds={"mongodb-geo": "Deployment"}))
    assert answer.source == "llm"
    assert answer.text == (
        "Deployment geo in namespace hotel: its `MONGO_ADDR` env var points to `mongodb-geo:27018`. "
        "Effect: Callers' requests fail."
    )


def test_no_model_answer_or_a_broken_one_gives_way_to_the_template():
    broken = FakeLLM({"answer": [{"kind": "Deployment", "effect": "callers see errors"}]})  # no mechanism
    for llm in (FakeLLM({}), broken):  # FakeLLM({}) has no answer: the model is unavailable
        assert AnswerWriter(llm).write(OOM, True, [DESCRIBE], {}, context(GEO_LINE)).source == "template"


# ---------- in diagnose(): ARGUS_M2_JUDGE_ANSWER ----------


def test_the_judge_answer_is_off_unless_switched_on(monkeypatch):
    assert DiagnosisConfig().judge_answer is False
    monkeypatch.setenv(JUDGE_ANSWER_SWITCH, "on")
    assert DiagnosisConfig().judge_answer is True
    assert DiagnosisConfig(judge_answer=False).judge_answer is False  # code wins
    monkeypatch.setenv(JUDGE_ANSWER_SWITCH, "judge")
    with pytest.raises(ValueError, match=JUDGE_ANSWER_SWITCH):
        DiagnosisConfig()  # a typo stops the run


@pytest.fixture
def hotel(monkeypatch) -> FakeReadExecutor:
    """The sweep's four reads at a fixed time: geo crash-loops on a 64Mi memory limit and frontend is
    fine. Plus the rules' test of geo, which shows the OOM kill."""
    monkeypatch.setattr(sweep, "now_utc", lambda: NOW)

    def listed(*items) -> str:
        return json.dumps({"kind": "List", "items": list(items)})

    def deployment(name: str, available: int) -> dict:
        template = {"metadata": {"labels": {"app": name}}}
        status = {"availableReplicas": available}
        return {
            "kind": "Deployment",
            "metadata": {"name": name},
            "spec": {"replicas": 1, "template": template},
            "status": status,
        }

    def pod(name: str, ready: bool, state: dict, last: dict | None = None, restarts: int = 0) -> dict:
        container = {"name": name, "ready": ready, "restartCount": restarts, "state": state}
        if last:
            container["lastState"] = {"terminated": last}
        return {
            "kind": "Pod",
            "metadata": {
                "name": f"{name}-5c8f9d-x1",
                "creationTimestamp": "2026-12-14T09:00:00Z",
                "labels": {"app": name, "pod-template-hash": "5c8f9d"},
                "ownerReferences": [{"kind": "ReplicaSet", "name": f"{name}-5c8f9d"}],
            },
            "spec": {"containers": [{"name": name, "resources": {"limits": {"memory": "64Mi"}}}]},
            "status": {
                "phase": "Running",
                "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
                "containerStatuses": [container],
            },
        }

    geo = pod(
        "geo",
        ready=False,
        state={"waiting": {"reason": "CrashLoopBackOff", "message": "back-off restarting failed container"}},
        last={"reason": "OOMKilled", "exitCode": 137, "finishedAt": "2026-12-14T09:59:20Z"},
        restarts=5,
    )
    return FakeReadExecutor(
        {
            READS["pods"].format(ns=NS): listed(geo, pod("frontend", ready=True, state={"running": {}})),
            READS["workloads"].format(ns=NS): listed(deployment("geo", 0), deployment("frontend", 1)),
            READS["services"].format(ns=NS): listed(),
            READS["events"].format(ns=NS): listed(),
            OOM.test: "Last State:  Terminated\n  Reason:  OOMKilled\n  Exit Code:  137",
        }
    )


def judged() -> DiagnosisConfig:
    """Built in the test, after conftest has cleared the shell's switches and the test set its own."""
    return DiagnosisConfig(namespace=NS, sweep=True, judge_answer=True)


def test_with_the_switch_on_a_judge_reads_the_answer_then_the_clusters_lines_about_the_origin(hotel):
    top = diagnose(SemanticContext(), config=judged(), reads=hotel).hypotheses[0]
    shown = judge_reads(top)
    assert shown[0] == TEMPLATE_ANSWER
    assert shown[1] == GEO_LINE  # the sweep's line about geo comes next
    assert not any(line.startswith("Report (") for line in shown)  # no report: its fix is not the cause
    assert not any("frontend" in line for line in shown)


def test_with_the_switch_off_the_top_hypothesis_is_worded_as_before(hotel):
    top = diagnose(
        SemanticContext(), config=DiagnosisConfig(namespace=NS, sweep=True), reads=hotel
    ).hypotheses[0]
    assert top.root_cause == "geo [resources] container OOMKilled or crash-looping"
    assert top.evidence[0].startswith("Report (template): Root cause: geo [resources]")


def test_with_a_model_the_checked_wording_reaches_the_judge(hotel):
    llm = model("its container is OOMKilled (exit `137`) at its memory limit `64Mi`")
    top = diagnose(SemanticContext(), config=judged(), llm=llm, reads=hotel).hypotheses[0]
    assert top.root_cause == (
        "Deployment geo in namespace hotel: its container is OOMKilled (exit `137`) at its memory limit "
        "`64Mi`. Effect: Callers' requests to it fail while it restarts."
    )


def test_the_dashboard_shows_the_answer_as_the_report(hotel):
    report = diagnose_report(SemanticContext(), config=judged(), reads=hotel)
    assert report["report_text"] == report["diagnosis"]["hypotheses"][0]["root_cause"]
    assert report["report_source"] == "template"


def test_the_trajectory_records_that_the_answer_was_for_a_judge(hotel, monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_LOGS_DIR", str(tmp_path))
    monkeypatch.setenv("ARGUS_M2_TRAJECTORY", "on")
    diagnose(SemanticContext(), config=judged(), reads=hotel)
    start = json.loads((tmp_path / "m2_trajectory.jsonl").read_text().splitlines()[0])
    assert start["config"]["judge_answer"] is True
