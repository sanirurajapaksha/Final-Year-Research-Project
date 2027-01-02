"""Fault rules (ARGUS_M2_FAULT_RULES, loop/named.py): rule mode names the fault the cluster shows."""

import re
from datetime import datetime

import pytest

from argus.contracts import AnomalySignal, SemanticContext
from argus.diagnosis.core.config import FAULT_RULES_SWITCH, DiagnosisConfig
from argus.diagnosis.core.models import Candidate, DiagContext, Evidence, HypothesisSpec
from argus.diagnosis.core.readonly import is_read_only
from argus.diagnosis.loop import named
from argus.diagnosis.loop.answer import VALUE, AnswerWriter, effect_of
from argus.diagnosis.loop.context_adapter import adapt
from argus.diagnosis.loop.controller import Controller
from argus.diagnosis.loop.generator import RuleGenerator
from argus.diagnosis.loop.scorer import RuleScorer
from argus.diagnosis.ports.fakes import FakeReadExecutor

NS = "hotel"
TAINT = (
    "no node can take its pods now: node kind-worker: untolerated taint `sre-fault=blocked:NoSchedule`; "
    "its pods tolerate `dummy-key`"
)
NOT_AUTHORIZED = (
    'error in its logs now: not authorized on geo-db to execute command { find: "geo" } (x37, last 12s ago)'
)
EVENTS = "kubectl get events -n hotel --field-selector reason=FailedScheduling"
PODS = "kubectl get pods -n hotel"
GEO_LOGS = "kubectl logs deployment/geo -n hotel --tail=200"


def context(signals, services=("geo", "search"), **extra):
    weights = {"geo": 1.5, "search": 1.0}
    return DiagContext(
        namespace=NS,
        candidates=[Candidate(service=s, weight=weights.get(s, 0.5)) for s in services],
        signals=signals,
        **extra,
    )


def drafted(ctx, k=3, refuted=frozenset()):
    return RuleGenerator(named=True).draft(ctx, k, refuted)


def only(ctx):
    """The one hypothesis the fault rules draft from `ctx`."""
    found = named.named_hypotheses(ctx, 0.8)
    assert len(found) == 1
    return found[0]


# ---------- drafting ----------


def test_without_the_switch_the_rules_draft_exactly_the_table():
    ctx = context({"geo": [("k8s", "untolerated_taint", TAINT)]})
    plain = RuleGenerator().draft(ctx, 6)
    assert [h.named for h in plain] == [""] * 6
    assert [(h.component, h.layer) for h in plain][:3] == [
        ("geo", "app-config"),
        ("geo", "k8s-network"),
        ("geo", "resources"),
    ]


def test_a_taint_is_the_first_guess_with_its_exact_values_and_replaces_the_table_for_its_component():
    ctx = context({"geo": [("k8s", "untolerated_taint", TAINT)]})
    hyps = drafted(ctx)
    first = hyps[0]
    assert (first.id, first.component, first.layer, first.named) == ("H1", "geo", "resources", "placement")
    assert first.fault.startswith("pods can't be scheduled (untolerated_taint): node kind-worker")
    assert "sre-fault=blocked:NoSchedule" in first.fault and "now:" not in first.fault
    assert first.test == EVENTS and first.confidence == 0.8
    assert [h.component for h in hyps[1:]] == ["search", "search"]  # the table's guesses about geo are gone


def test_a_named_fault_comes_first_even_on_a_lower_candidate():
    ctx = context({"search": [("k8s", "scaled_to_zero", "scaled to 0 replicas now: no pods run it")]})
    hyps = drafted(ctx)
    assert (hyps[0].component, hyps[0].named) == ("search", "scaled-to-zero")
    assert [h.component for h in hyps[1:]] == ["geo", "geo"]


def test_named_faults_on_several_components_come_in_the_candidates_order():
    ctx = context(
        {
            "search": [("k8s", "scaled_to_zero", "scaled to 0 replicas now: no pods run it")],
            "geo": [("k8s", "untolerated_taint", TAINT)],
        }
    )
    assert [(h.component, h.named) for h in drafted(ctx)[:2]] == [
        ("geo", "placement"),
        ("search", "scaled-to-zero"),
    ]


def test_a_tried_named_fault_is_not_drafted_again_and_its_component_gets_no_table_guesses():
    ctx = context({"geo": [("k8s", "untolerated_taint", TAINT)]})
    first = drafted(ctx)[0]
    later = drafted(ctx, k=6, refuted={(first.component, first.fault), (first.component, first.layer)})
    assert {h.component for h in later} == {"search"}


@pytest.mark.parametrize(
    ("name", "evidence", "layer", "rule", "test"),
    [
        (
            "NodeNotFound",
            "NodeNotFound now: 1/1 pods not ready; bound to node ghost-7, which does not exist",
            "resources",
            "missing-node",
            "kubectl get node ghost-7",
        ),
        (
            "ImagePullBackOff",
            "ImagePullBackOff now: 1/1 pods not ready; image geo:nope",
            "code",
            "cant-start",
            PODS,
        ),
        ("ErrImagePull", "ErrImagePull now: 1/1 pods not ready", "code", "cant-start", PODS),
        ("InvalidImageName", "InvalidImageName now: 1/1 pods not ready", "code", "cant-start", PODS),
        (
            "CreateContainerConfigError",
            'CreateContainerConfigError now: 1/1 pods not ready; configmap "geo-config" not found',
            "app-config",
            "cant-start",
            PODS,
        ),
        (
            "CreateContainerError",
            "CreateContainerError now: 1/1 pods not ready",
            "app-config",
            "cant-start",
            PODS,
        ),
        (
            "scaled_to_zero",
            "scaled to 0 replicas now: no pods run it",
            "resources",
            "scaled-to-zero",
            "kubectl get deployment geo -n hotel",
        ),
        ("node_selector_mismatch", "no node can take its pods now: x", "resources", "placement", EVENTS),
        ("node_affinity_mismatch", "no node can take its pods now: x", "resources", "placement", EVENTS),
        ("too_big_for_nodes", "no node can take its pods now: x", "resources", "placement", EVENTS),
        ("nodes_cordoned", "no node can take its pods now: x", "resources", "placement", EVENTS),
        ("nodes_not_ready", "no node can take its pods now: x", "resources", "placement", EVENTS),
    ],
)
def test_each_problem_seen_now_has_its_own_rule(name, evidence, layer, rule, test):
    spec = only(context({"geo": [("k8s", name, evidence)]}))
    assert (spec.component, spec.layer, spec.named, spec.test) == ("geo", layer, rule, test)
    assert is_read_only(spec.test)
    assert "now:" not in spec.fault


@pytest.mark.parametrize(
    ("name", "evidence"),
    [
        ("Pending", "Pending now: 1/1 pods not ready"),  # why it waits is the placement finding's to say
        ("NodeNotFound", "NodeNotFound now: 1/1 pods not ready; bound to node ghost-7, which..."),  # cut off
        ("CrashLoopBackOff", "CrashLoopBackOff now: 1/1 pods not ready"),
        ("log_error", "error in its logs now: open /data/db: permission denied (x3)"),  # a file, not a login
        (
            "warning_event",
            "Failed to pull image: unauthorized: authentication required",
        ),  # an event, not a log
    ],
)
def test_problems_no_rule_can_name_leave_the_table(name, evidence):
    source = "log" if name.startswith("log_") else "k8s"
    ctx = context({"geo": [(source, name, evidence)]})
    assert named.named_hypotheses(ctx, 0.8) == []
    assert drafted(ctx)[0].component == "geo" and drafted(ctx)[0].named == ""


def test_a_pod_that_cant_pull_from_a_private_registry_is_a_cant_start_fault_not_a_login():
    evidence = "ImagePullBackOff now: 1/1 pods not ready; unauthorized: authentication required"
    assert only(context({"geo": [("k8s", "ImagePullBackOff", evidence)]})).named == "cant-start"


def test_a_statefulset_scaled_to_zero_is_read_as_one():
    ctx = context({"geo": [("k8s", "scaled_to_zero", "scaled to 0 replicas now: no pods run it")]})
    ctx = ctx.model_copy(update={"kinds": {"geo": "StatefulSet"}})
    assert only(ctx).test == "kubectl get statefulset geo -n hotel"


def test_the_clue_free_preset_gives_a_named_fault_the_same_confidence_as_every_guess():
    ctx = context({"geo": [("k8s", "untolerated_taint", TAINT)]})
    hyps = RuleGenerator(use_clues=False, named=True).draft(ctx, 3)
    assert hyps[0].named == "placement" and {h.confidence for h in hyps} == {0.5}


def test_a_fault_is_cleaned_and_cut_short():
    long_line = "error in its logs now: not authorized on geo-db password=hunter2 " + "x" * 400
    spec = only(context({"geo": [("log", "log_error", long_line)]}))
    assert "hunter2" not in spec.fault and spec.fault.endswith("` [truncated]")
    assert len(spec.fault) <= named.FAULT_CHARS + len(" [truncated]")


def test_a_secret_is_redacted_before_the_quote_is_cut_so_no_part_of_it_is_left():
    key = "sk-" + "a1b2c3d4e5" * 3  # built here, so no key-like string sits in the repo
    line = (
        "error in its logs now: not authorized on geo-db " + "y" * 127 + " " + key + " (x2)"
    )  # the cut falls in it
    spec = only(context({"geo": [("log", "log_error", line)]}))
    assert "sk-" not in spec.fault and spec.fault.endswith("` [truncated]")


def test_a_backtick_in_the_log_line_can_t_end_the_quote_early():
    line = "error in its logs now: SELECT command denied to user 'app'@'%' for table `orders` (x3)"
    spec = only(context({"orders": [("log", "log_error", line)]}, services=("orders", "orders-mysql")))
    assert spec.fault.endswith("`SELECT command denied to user 'app'@'%' for table 'orders'`")


# ---------- a refused login: whom to blame ----------

HOTEL = ("geo", "search", "mongodb-geo", "mongodb-rate", "memcached-rate", "rate")


def test_a_refused_login_blames_the_database_whose_name_shares_a_word_with_the_client():
    spec = only(context({"geo": [("log", "log_error", NOT_AUTHORIZED)]}, services=HOTEL))
    assert (spec.component, spec.layer, spec.named, spec.test) == (
        "mongodb-geo",
        "dependency",
        "login",
        GEO_LOGS,
    )
    assert spec.fault == (
        "refuses the login or queries of its clients; one logs "
        '`not authorized on geo-db to execute command { find: "geo" }`'
    )  # geo is named only inside the quote
    assert spec.explains == ["mongodb-geo", "geo"]


def test_a_refused_login_replaces_the_table_for_the_client_and_the_database():
    hyps = drafted(context({"geo": [("log", "log_error", NOT_AUTHORIZED)]}, services=HOTEL), k=6)
    assert hyps[0].component == "mongodb-geo"
    assert not {"geo", "mongodb-geo"} & {h.component for h in hyps[1:]}


def test_the_kind_of_database_the_wording_points_at_tells_two_stores_apart():
    line = "error in its logs now: not authorized on rate-db to execute command (x3)"  # MongoDB's words
    assert only(context({"rate": [("log", "log_error", line)]}, services=HOTEL)).component == "mongodb-rate"


def test_two_stores_the_wording_cant_tell_apart_leave_the_blame_on_the_client():
    line = "error in its logs now: db.Find failed: unauthorized (x3)"
    spec = only(context({"rate": [("log", "log_error", line)]}, services=HOTEL))
    assert spec.component == "rate"
    assert spec.fault == "its login or queries to a dependency are refused: `db.Find failed: unauthorized`"


def test_a_database_named_in_the_line_beats_one_that_shares_a_word():
    line = "error in its logs now: unauthorized by user-mongo:27017 (x2)"
    ctx = context({"orders": [("log", "log_error", line)]}, services=("orders", "orders-db", "user-mongo"))
    assert only(ctx).component == "user-mongo"


def test_a_database_the_client_calls_in_m1s_graph_is_blamed():
    line = "error in its logs now: NOAUTH Authentication required. (x9)"
    ctx = context(
        {"checkout": [("log", "log_error", line)]},
        services=("checkout", "cart-redis", "orders-mongo"),
        links=[("checkout", "cart-redis"), ("checkout", "orders-mongo")],  # Redis's words pick the one
    )
    assert only(ctx).component == "cart-redis"


def test_mysqls_words_pick_mariadb_over_redis():
    line = "error in its logs now: (1045, \"Access denied for user '_5e5'@'%' (using password: YES)\") (x4)"
    services = ("frappe-worker-short", "frappe-mariadb-subchart", "frappe-redis-cache")
    ctx = context({"frappe-worker-short": [("log", "log_error", line)]}, services=services)
    assert only(ctx).component == "frappe-mariadb-subchart"


def test_a_database_that_logs_the_refusal_itself_is_blamed():
    line = "error in its logs now: Authentication failed (x5)"
    spec = only(context({"mongodb-geo": [("log", "log_error", line)]}, services=HOTEL))
    assert spec.component == "mongodb-geo"
    assert spec.test == "kubectl logs deployment/mongodb-geo -n hotel --tail=200"


def test_a_database_that_logs_the_refusal_is_blamed_even_when_another_store_shares_its_word():
    line = "error in its logs now: Authentication failed (x5)"  # no kind words; memcached-rate shares "rate"
    ctx = context(
        {"mongodb-rate": [("log", "log_error", line)]}, services=("rate", "mongodb-rate", "memcached-rate")
    )
    assert only(ctx).component == "mongodb-rate"


def test_two_stores_named_in_the_line_leave_the_blame_on_the_client_whatever_its_graph_says():
    line = "error in its logs now: unauthorized by orders-db and users-db (x2)"
    ctx = context(
        {"checkout": [("log", "log_error", line)]},
        services=("checkout", "orders-db", "users-db", "session-db"),
        links=[("checkout", "session-db")],
    )
    assert only(ctx).component == "checkout"


def test_a_word_like_service_in_common_doesnt_tie_a_client_to_a_store():
    line = "error in its logs now: db.Find failed: unauthorized (x3)"
    ctx = context(
        {"search-service": [("log", "log_error", line)]}, services=("search-service", "mongodb-service")
    )
    assert only(ctx).component == "search-service"


def test_a_service_named_in_the_line_is_blamed_only_if_it_is_a_database():
    line = "error in its logs now: db.Find for user failed: unauthorized (x4)"
    ctx = context({"frontend": [("log", "log_error", line)]}, services=("frontend", "user"))
    assert only(ctx).component == "frontend"


def test_a_database_s_own_permission_wording_counts_but_a_file_s_does_not():
    line = "error in its logs now: permission denied for table orders (x2)"
    ctx = context({"orders": [("log", "log_error", line)]}, services=("orders", "orders-postgres"))
    assert only(ctx).component == "orders-postgres"


def test_the_fault_quotes_the_refused_error_among_several():
    line = (
        "error in its logs now: dial tcp mongodb-geo:27017: i/o timeout (x2, last 1m ago); "
        "also: not authorized on geo-db to execute command (x37, last 12s ago)"
    )
    spec = only(context({"geo": [("log", "log_error", line)]}, services=HOTEL))
    assert "not authorized on geo-db" in spec.fault and "i/o timeout" not in spec.fault


def test_m1s_own_log_signals_count_as_well():
    line = "geo.go:88 query failed: not authorized on geo-db to execute command"
    assert only(context({"geo": [("log", "mongo_error", line)]}, services=HOTEL)).component == "mongodb-geo"


# ---------- judging the reads ----------


def judged(spec, output, ok=True, ctx=None):
    hyp = spec.model_copy(update={"id": "H1"})
    evidence = Evidence(id="E1", hyp_id="H1", command=hyp.test, output=output, ok=ok)
    return RuleScorer().score(evidence, {"H1": hyp}, ctx or context({})).get("H1", "neutral")


def spec_for(name, evidence, component="geo"):
    return only(context({component: [("k8s", name, evidence)]}, services=HOTEL))


EVENTS_HEADER = "LAST SEEN   TYPE      REASON             OBJECT                       MESSAGE\n"


@pytest.mark.parametrize(
    ("output", "ok", "verdict"),
    [
        (
            EVENTS_HEADER
            + "2m  Warning  FailedScheduling  pod/geo-6b8d9c7f5-x2xkq  0/2 nodes are available: "
            "1 node(s) had untolerated taint {sre-fault: blocked}",
            True,
            "strong-support",
        ),
        (
            EVENTS_HEADER + "2m  Warning  FailedScheduling  pod/mongodb-geo-6b8d9c7f5-x2xkq  0/2 ...",
            True,
            "weak-refute",
        ),
        ("No resources found in hotel namespace.", True, "weak-refute"),
        ("error: the server doesn't have a resource type", False, "neutral"),
    ],
)
def test_placement_is_borne_out_by_a_failedscheduling_event_for_its_pods(output, ok, verdict):
    assert judged(spec_for("untolerated_taint", TAINT), output, ok) == verdict


@pytest.mark.parametrize(
    ("output", "ok", "verdict"),
    [
        ('Error from server (NotFound): nodes "ghost-7" not found', False, "strong-support"),
        (
            "NAME      STATUS   ROLES    AGE   VERSION\nghost-7   Ready    <none>   3d    v1.30.0",
            True,
            "strong-refute",
        ),
        ('Error from server (Forbidden): nodes "ghost-7" is forbidden', False, "neutral"),
        ("ghost-7   Ready    <none>   3d    v1.30.0", False, "neutral"),  # a failed read says nothing
        ("Error from server (NotFound): the server could not find the requested resource", False, "neutral"),
        ("unavailable", False, "neutral"),
    ],
)
def test_a_missing_node_is_borne_out_when_kubectl_cant_find_it(output, ok, verdict):
    spec = spec_for(
        "NodeNotFound", "NodeNotFound now: 1/1 pods not ready; bound to node ghost-7, which does not exist"
    )
    assert judged(spec, output, ok) == verdict


PODS_HEADER = "NAME                     READY   STATUS             RESTARTS   AGE\n"


@pytest.mark.parametrize(
    ("rows", "ok", "verdict"),
    [
        ("geo-6b8d9c7f5-x2xkq   0/1   ImagePullBackOff   0   3m", True, "strong-support"),
        ("geo-6b8d9c7f5-x2xkq   0/1   Init:ErrImagePull   0   3m", True, "strong-support"),
        (
            "geo-6b8d9c7f5-x2xkq   1/1   Running   0   3m\ngeo-6b8d9c7f5-a1b2c   1/1   Running   0   3m",
            True,
            "strong-refute",
        ),
        ("geo-6b8d9c7f5-x2xkq   0/1   Running   0   3m", True, "neutral"),  # up, not ready: something else
        (  # a rollout: the new pod can't pull its image while the old one still runs
            "geo-6b8d9c7f5-x2xkq   1/1   Running   0   3d\n"
            "geo-7c9e0d8a6-b3c4d   0/1   ImagePullBackOff   0   3m",
            True,
            "strong-support",
        ),
        (  # one pod up, one still waiting for a node: not borne out, not refuted
            "geo-6b8d9c7f5-x2xkq   1/1   Running   0   3m\ngeo-6b8d9c7f5-a1b2c   0/1   Pending   0   3m",
            True,
            "neutral",
        ),
        ("mongodb-geo-6b8d9c7f5-x2xkq   0/1   ImagePullBackOff   0   3m", True, "neutral"),  # not its pods
        ("geo-6b8d9c7f5-x2xkq   0/1   ImagePullBackOff   0   3m", False, "neutral"),
    ],
)
def test_cant_start_is_borne_out_by_its_pods_state(rows, ok, verdict):
    spec = spec_for("ImagePullBackOff", "ImagePullBackOff now: 1/1 pods not ready")
    assert judged(spec, PODS_HEADER + rows, ok) == verdict


@pytest.mark.parametrize(
    ("row", "verdict"),
    [
        ("geo   0/0   0   0   5m", "strong-support"),
        ("geo   1/1   1   1   5m", "strong-refute"),
        ("geo   0/2   2   0   5m", "strong-refute"),  # scaled back up, its pods not ready yet
        ("geo-db   0/0   0   0   5m", "neutral"),
    ],
)
def test_scaled_to_zero_is_borne_out_by_a_ready_column_of_zero_wanted(row, verdict):
    spec = spec_for("scaled_to_zero", "scaled to 0 replicas now: no pods run it")
    assert judged(spec, "NAME   READY   UP-TO-DATE   AVAILABLE   AGE\n" + row) == verdict


@pytest.mark.parametrize(
    ("output", "ok", "verdict"),
    [
        (
            "2026-12-29T10:00:01Z ERR query failed: not authorized on geo-db to execute command",
            True,
            "strong-support",
        ),
        ("2026-12-29T10:00:01Z INF serving on :8083", True, "weak-refute"),
        ("", True, "neutral"),
        ("Error from server (BadRequest): container geo is waiting to start", False, "neutral"),
    ],
)
def test_a_refused_login_is_borne_out_by_the_client_s_logs(output, ok, verdict):
    spec = only(context({"geo": [("log", "log_error", NOT_AUTHORIZED)]}, services=HOTEL))
    assert judged(spec, output, ok) == verdict


# ---------- a refused login: is a database meant at all? ----------

WRONG_PASSWORD = "login failed: invalid password for user Cornell_12"


@pytest.mark.parametrize(
    "line",
    [
        WRONG_PASSWORD,  # a customer's typing mistake, logged by the app's own login page
        "login failed: user Cornell_12 is not in the database",
        "access denied for user bob@example.com",  # an email address, not MySQL's 'bob'@'host'
        "authentication failed for customer 42",
        "user 42 not authorized on account 7",
        "GET /api/user: 401 Unauthorized",  # a web API's answer
        "Response status code does not indicate success: 401 (Unauthorized).",
        "this endpoint requires authentication",
    ],
)
def test_a_refusal_with_no_sign_of_a_database_is_not_a_database_fault(line):
    signals = {"user": [("log", "log_error", f"error in its logs now: {line} (x3)")]}
    assert named.named_hypotheses(context(signals, services=("user", "mongodb-user")), 0.8) == []


@pytest.mark.parametrize(
    "line",
    [
        'FTL cmd/geo/db.go:39 > not authorized on geo-db to execute command { count: "geo" }',
        "(Unauthorized) command find requires authentication",
        "server returned error on SASL authentication step: Authentication failed.",
        "pymongo.errors.OperationFailure: Authentication failed.",
        "(1045, \"Access denied for user '_5e5'@'10.0.0.7' (using password: YES)\")",
        "SELECT command denied to user 'app'@'%' for table 'orders'",
        "Connections using insecure transport are prohibited while --require_secure_transport=ON.",
        'FATAL: password authentication failed for user "saleor"',
        'no pg_hba.conf entry for host "10.0.0.7", user "saleor"',
        "permission denied for table orders",
        "NOAUTH Authentication required.",
        "WRONGPASS invalid username-password pair or user is disabled.",
        "redis.exceptions.AuthenticationError: invalid password",
        "connect orders_db: login failed",
    ],
)
def test_a_database_s_own_words_or_its_name_in_the_line_make_it_a_database_fault(line):
    spec = only(context({"geo": [("log", "log_error", f"error in its logs now: {line} (x3)")]}))
    assert (spec.named, spec.layer) == ("login", "dependency")
    assert judged(spec, f"INF serving on :8083\n{line}\n") == "strong-support"


def test_a_customer_s_wrong_password_changes_nothing_about_the_guesses():
    ctx = context(
        {
            "geo": [("log", "log_error", "error in its logs now: dial tcp: connection refused (x9)")],
            "user": [("log", "log_error", f"error in its logs now: {WRONG_PASSWORD} (x3)")],
        },
        services=("geo", "user", "mongodb-geo", "mongodb-user"),
    )
    assert drafted(ctx, k=6) == RuleGenerator().draft(ctx, 6)
    assert drafted(ctx)[0].component == "geo"


def test_the_database_s_refusal_is_quoted_not_the_customer_s_wrong_password_beside_it():
    line = (
        f"error in its logs now: {WRONG_PASSWORD} (x2); "
        "also: not authorized on user-db to execute command (x9)"
    )
    spec = only(context({"user": [("log", "log_error", line)]}, services=("user", "mongodb-user")))
    assert spec.component == "mongodb-user"
    assert "not authorized on user-db" in spec.fault and "Cornell_12" not in spec.fault


def test_a_customer_s_wrong_password_does_not_bear_out_a_refused_database_login():
    spec = only(context({"geo": [("log", "log_error", NOT_AUTHORIZED)]}, services=HOTEL))
    assert judged(spec, f"INF serving on :8083\nERR {WRONG_PASSWORD}") == "weak-refute"


def test_a_database_s_own_logs_need_no_other_sign():
    line = "error in its logs now: Authentication failed (x5)"
    spec = only(context({"mongodb-geo": [("log", "log_error", line)]}, services=HOTEL))
    assert judged(spec, "ACCESS Authentication failed") == "strong-support"


def test_an_llm_guess_with_the_same_read_is_judged_by_the_usual_rules():
    guess = HypothesisSpec(component="geo", layer="code", fault="bad image", test=PODS, source="llm")
    assert judged(guess, PODS_HEADER + "geo-6b8d9c7f5-x2xkq   0/1   ImagePullBackOff   0   3m") == "neutral"


@pytest.mark.parametrize(
    ("pod", "mine"),
    [
        ("geo-6b8d9c7f5-x2xkq", True),
        ("geo-0", True),
        ("geo-x2xkq", True),
        ("mongodb-geo-6b8d9c7f5-x2xkq", False),
        ("geo-db-7f8d9c5b6-abcde", False),
        ("geo-db-abcde", False),  # geo-db's daemonset pod
        ("geo", False),
    ],
)
def test_a_workload_s_pods_are_told_apart_from_similar_names(pod, mine):
    assert named._pod_of("geo", pod) is mine


def test_every_read_the_rules_choose_is_read_only():
    tests = {named.PLACEMENT_TEST, named.NODE_TEST, named.PODS_TEST, named.REPLICAS_TEST, named.LOGIN_TEST}
    for template in tests:
        command = template.format(ns=NS, node="kind-worker", kind="deployment", svc="geo")
        assert is_read_only(command), command


# ---------- the whole loop, the switch and the answer ----------


def test_rule_mode_confirms_the_taint_with_its_values():
    ctx = context({"geo": [("k8s", "untolerated_taint", TAINT)]})
    events = (
        EVENTS_HEADER + "1m  Warning  FailedScheduling  pod/geo-6b8d9c7f5-x2xkq  0/2 nodes: untolerated taint"
    )
    reads = FakeReadExecutor({EVENTS: events})
    result = Controller(DiagnosisConfig(fault_rules=True), reads=reads, scorer=RuleScorer()).run(ctx)
    top, p = result.belief.ranked()[0]
    assert result.report.stop_reason == "confident" and p >= 0.80
    assert (
        result.hypotheses[top].named == "placement"
        and "sre-fault=blocked:NoSchedule" in result.hypotheses[top].fault
    )


def test_rule_mode_confirms_a_revoked_login_on_the_database():
    ctx = context({"geo": [("log", "log_error", NOT_AUTHORIZED)]}, services=HOTEL)
    reads = FakeReadExecutor({GEO_LOGS: "ERR query failed: not authorized on geo-db to execute command"})
    result = Controller(DiagnosisConfig(fault_rules=True), reads=reads, scorer=RuleScorer()).run(ctx)
    top, p = result.belief.ranked()[0]
    assert result.report.stop_reason == "confident" and p >= 0.80
    assert result.hypotheses[top].component == "mongodb-geo"


def test_with_the_switch_off_the_loop_drafts_no_named_fault():
    ctx = context({"geo": [("k8s", "untolerated_taint", TAINT)]})
    result = Controller(DiagnosisConfig(fault_rules=False), scorer=RuleScorer()).run(ctx)
    assert all(h.named == "" for h in result.hypotheses.values())


def test_the_llm_s_rule_fallback_names_faults_too():
    controller = Controller(DiagnosisConfig(fault_rules=True, generator="llm"))
    assert controller.generator.fallback.named is True


@pytest.mark.parametrize(("value", "on"), [("on", True), ("1", True), ("", False), ("off", False)])
def test_the_switch(monkeypatch, value, on):
    monkeypatch.setenv(FAULT_RULES_SWITCH, value)
    assert DiagnosisConfig().fault_rules is on


def test_a_mistyped_switch_stops_the_run(monkeypatch):
    monkeypatch.setenv(FAULT_RULES_SWITCH, "yse")
    with pytest.raises(ValueError, match=FAULT_RULES_SWITCH):
        DiagnosisConfig()


def test_the_adapter_hands_every_kept_signal_to_the_rules():
    at = datetime(2026, 12, 29, 10, 0)
    signals = [
        AnomalySignal(service="geo", source="k8s", name="untolerated_taint", timestamp=at, evidence=TAINT),
        AnomalySignal(service="geo", source="log", name="log_error", timestamp=at, evidence="x"),
        AnomalySignal(service="rate", source="metric", name="latency_p99", timestamp=at, evidence="y"),
    ]
    diag = adapt(SemanticContext(services=["geo", "rate"], kept_signals=signals), NS)
    assert diag.signals == {
        "geo": [("k8s", "untolerated_taint", TAINT), ("log", "log_error", "x")],
        "rate": [("metric", "latency_p99", "y")],
    }


@pytest.mark.parametrize(
    ("name", "evidence", "component", "effect"),
    [
        ("log_error", NOT_AUTHORIZED, "geo", "it refuses its clients' logins or queries"),
        (
            "log_error",
            "error in its logs now: db.Find failed: unauthorized (x3)",
            "rate",
            "its logins or queries are refused",
        ),
        ("scaled_to_zero", "scaled to 0 replicas now: no pods run it", "geo", "no pods run it"),
        (
            "NodeNotFound",
            "NodeNotFound now: 1/1 pods not ready; bound to node ghost-7, which does not exist",
            "geo",
            "stuck on a node that is gone",
        ),
        (
            "CreateContainerConfigError",
            'CreateContainerConfigError now: configmap "x" not found',
            "geo",
            "can't start",
        ),
        ("untolerated_taint", TAINT, "geo", "can't be scheduled"),
    ],
)
def test_the_answer_says_what_each_named_fault_does(name, evidence, component, effect):
    source = "log" if name.startswith("log_") else "k8s"
    spec = only(context({component: [(source, name, evidence)]}, services=HOTEL))
    assert effect in effect_of(spec)


def test_rule_mode_s_answer_states_a_named_fault_once():
    ctx = context(
        {"geo": [("k8s", "untolerated_taint", TAINT)]},
        symptoms=[f"geo: {TAINT}"],
        kinds={"geo": "Deployment"},
    )
    text = AnswerWriter().write(only(ctx), True, [], {}, ctx).text
    assert text.startswith("Deployment geo in namespace hotel: pods can't be scheduled (untolerated_taint)")
    assert text.count("sre-fault=blocked:NoSchedule") == 1 and "the cluster shows" not in text


def test_rule_mode_s_answer_for_a_refused_login_names_the_client_only_inside_the_quote():
    ctx = context(
        {"geo": [("log", "log_error", NOT_AUTHORIZED)]},
        services=HOTEL,
        symptoms=[f"geo: {NOT_AUTHORIZED}"],
        kinds={"geo": "Deployment", "mongodb-geo": "Deployment"},
    )
    text = AnswerWriter().write(only(ctx), True, [], {}, ctx).text
    assert text.startswith(
        "Deployment mongodb-geo in namespace hotel: refuses the login or queries of its clients"
    )
    assert "Effect: It refuses its clients' logins or queries" in text
    assert re.search(r"(?<![\w-])geo(?![\w-])", VALUE.sub(" ", text)) is None  # only inside the quote


def test_a_refused_login_takes_the_weight_of_the_client_whose_logs_bear_it():
    ctx = context({"geo": [("log", "log_error", NOT_AUTHORIZED)]}, services=HOTEL)  # geo 1.5, mongodb-geo 0.5
    spec = only(ctx)
    controller = Controller(DiagnosisConfig(fault_rules=True))
    assert controller._prior(spec, ctx) == pytest.approx(0.8 * 1.5)
    plain = HypothesisSpec(
        component="mongodb-geo", layer="dependency", fault="f", test=GEO_LOGS, confidence=0.8
    )
    assert controller._prior(plain, ctx) == pytest.approx(0.8 * 0.5)  # a guess that explains nothing else


def test_without_graph_priors_a_named_fault_has_only_its_confidence():
    ctx = context({"geo": [("log", "log_error", NOT_AUTHORIZED)]}, services=HOTEL)
    controller = Controller(DiagnosisConfig(fault_rules=True, graph_priors="off"))
    assert controller._prior(only(ctx), ctx) == pytest.approx(0.8)
