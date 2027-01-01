import copy
import json
import os
import subprocess
import sys

import pytest

from argus.safety.command.kubectl_ast import ParseError
from argus.safety.effects.cluster_copy import ClusterCopy, CopyError, key_of
from argus.safety.effects.effects import (
    CannotTell,
    WrongCommand,
    add_deletions,
    diff_states,
    effects,
    kind_of,
    names_an_object,
    refused_requests,
)
from argus.safety.effects.user_rules import UserRuleBroken
from argus.safety.verify import not_on_copy


def obj(kind, name, namespace="hr", api_version="v1", owner=None):
    """A small object. owner is (kind, name)."""
    meta = {"name": name, "uid": "uid-" + name, "resourceVersion": "1"}
    if namespace != "":
        meta["namespace"] = namespace
    if owner is not None:
        meta["ownerReferences"] = [{"kind": owner[0], "name": owner[1], "uid": "uid-" + owner[1]}]
    return {"apiVersion": api_version, "kind": kind, "metadata": meta, "spec": {}}


def deployment(name, replicas=1):
    result = obj("Deployment", name, api_version="apps/v1")
    result["spec"] = {"replicas": replicas}
    return result


def state_of(*objects):
    state = {}
    for item in objects:
        state[key_of(item)] = item
    return state


def log(method, path, status, text):
    """One line of kubectl's -v=6 log, as kubectl v1.32.5 writes it."""
    return (
        "I1217 01:36:37.976170     609 round_trippers.go:560] "
        + method
        + " https://127.0.0.1:26443"
        + path
        + " "
        + str(status)
        + " "
        + text
        + " in 4 milliseconds"
    )


def refused(*lines, last='Error from server (NotFound): pods "nope" not found'):
    """kubectl answers every command with exit code 1 and this log."""
    stderr = "\n".join(list(lines) + [last])

    def respond(args):
        return 1, "", stderr

    return respond


def times_out(args):
    raise subprocess.TimeoutExpired(args, 20)


class FakeCopy:
    """Stands in for a loaded ClusterCopy: commands are answered by `respond`, and state() returns
    `states` in order. Calls made while putting the copy back always succeed."""

    def __init__(self, respond=None, states=None):
        self.user_rules = False
        self.incomplete_kinds = set()
        self.unread_kinds = set()
        self.api_paths = {
            "v1 Pod": ("pods", True),
            "v1 Namespace": ("namespaces", False),
            "apps/v1 Deployment": ("deployments", True),
            "apiregistration.k8s.io/v1 APIService": ("apiservices", False),
        }
        self.respond = respond
        self.states = states or []
        self.calls = []
        self.replaced = []
        self.created = []
        self.deleted = []
        self.asked = []
        self.protected = []

    def kubectl(self, args, stdin_text=None, timeout_s=60):
        self.calls.append(args)
        code, out, err = self.respond(args)
        return subprocess.CompletedProcess(args, code, out, err)

    def state(self):
        return self.states.pop(0)

    def replace(self, body, subresource):
        self.replaced.append((key_of(body), subresource))
        return 200, body

    def delete(self, item):
        self.deleted.append(key_of(item))

    def create_one(self, item, new_uids):
        self.created.append(key_of(item))
        return ""

    def object_uri(self, item, with_name):
        return key_of(item)

    def api(self, method, path, body=None, token=None):
        """Only the user's rules use this: the deletions they refuse are in `protected`."""
        self.asked.append(method + " " + path)
        for key in self.protected:
            if path.startswith(key + "?"):
                return 422, {"message": DENIED}
        return 200, {}


# Commands that need no run on the copy


@pytest.mark.parametrize(
    "command, note",
    [
        ("kubectl get pods -n hr", "kubectl get only reads"),
        ("kubectl wait deploy/geo --for=condition=Available -n hr", "kubectl wait only reads"),
        ("kubectl cp geo-1:/tmp/log.txt log.txt -n hr", "kubectl cp out of a pod only reads files"),
    ],
)
def test_a_command_that_only_reads_changes_nothing_and_never_runs(command, note):
    fake = FakeCopy()
    assert effects(fake, {}, command) == ([], note)
    assert fake.calls == []


@pytest.mark.parametrize(
    "command",
    [
        "kubectl edit deploy geo -n hr",
        "kubectl apply edit-last-applied deploy/geo -n hr",
        "kubectl exec geo-1 -n hr -- rm -rf /data",
        "kubectl cp notes.txt geo-1:/tmp/notes.txt -n hr",
    ],
)
def test_a_command_whose_change_the_copy_cant_show_cannot_tell(command):
    with pytest.raises(WrongCommand):  # the agent has to send another command; no human is asked
        effects(FakeCopy(), {}, command)


def test_a_command_kubectl_would_reject_is_a_parse_error():
    with pytest.raises(ParseError):
        effects(FakeCopy(), {}, "kubectl frobnicate geo")


# The dry-run and the real run


def test_a_dry_run_is_compared_with_the_copys_version():
    geo = deployment("geo", replicas=1)
    patched = copy.deepcopy(geo)
    patched["spec"]["replicas"] = 3
    patched["metadata"]["resourceVersion"] = "2"  # changed by every write, so not an effect
    fake = FakeCopy(lambda args: (0, json.dumps(patched), ""))
    found, note = effects(
        fake, state_of(geo), 'kubectl patch deploy geo -n hr -p \'{"spec":{"replicas":3}}\''
    )
    assert found == [
        {
            "object": "Deployment hr/geo",
            "action": "changed",
            "changes": [{"field": "spec.replicas", "before": 1, "after": 3}],
        }
    ]
    assert note == ""
    assert "--dry-run=server" in fake.calls[0]


def test_a_dry_run_that_shows_no_change_is_decided_by_a_real_run_and_the_copy_is_put_back():
    geo = deployment("geo", replicas=2)
    scaled = copy.deepcopy(geo)
    scaled["spec"]["replicas"] = 0
    before = state_of(geo)

    def respond(args):
        if "--dry-run=server" in args:
            return 0, json.dumps(geo), ""  # scale prints the object as it was before the change
        return 0, "deployment.apps/geo scaled", ""

    fake = FakeCopy(respond, states=[state_of(scaled), before])
    found, note = effects(fake, before, "kubectl scale deploy geo --replicas=0 -n hr")
    assert found == [
        {
            "object": "Deployment hr/geo",
            "action": "changed",
            "changes": [{"field": "spec.replicas", "before": 2, "after": 0}],
        }
    ]
    assert fake.replaced == [("Deployment hr/geo", "")]
    assert fake.states == []  # the state was listed twice: after the run, and to check the restore


def test_a_copy_that_cant_be_put_back_is_a_copy_error():
    geo = deployment("geo", replicas=2)
    scaled = copy.deepcopy(geo)
    scaled["spec"]["replicas"] = 0

    def respond(args):
        return 0, json.dumps(geo), ""

    fake = FakeCopy(respond, states=[state_of(scaled), state_of(scaled), state_of(scaled)])
    with pytest.raises(CopyError, match="put back"):
        effects(fake, state_of(geo), "kubectl scale deploy geo --replicas=0 -n hr")


def test_a_real_run_that_times_out_with_no_change_cannot_tell():
    fake = FakeCopy(times_out, states=[{}])
    with pytest.raises(CannotTell, match="still running"):
        effects(fake, {}, "kubectl drain w1 --ignore-daemonsets")


def test_a_real_run_that_times_out_after_a_change_keeps_it_and_evicted_pods_count_as_deleted():
    node = obj("Node", "w1", namespace="")
    geo_pod = obj("Pod", "geo-1")
    cordoned = copy.deepcopy(node)
    cordoned["spec"]["unschedulable"] = True
    evicted = copy.deepcopy(geo_pod)
    evicted["metadata"]["deletionTimestamp"] = "2026-12-17T00:00:00Z"
    before = state_of(node, geo_pod)
    fake = FakeCopy(times_out, states=[state_of(cordoned, evicted), before])
    found, note = effects(fake, before, "kubectl drain w1 --ignore-daemonsets")
    assert found == [
        {
            "object": "Node /w1",
            "action": "changed",
            "changes": [{"field": "spec.unschedulable", "before": "(none)", "after": True}],
        },
        {"object": "Pod hr/geo-1", "action": "deleted", "because": "it is marked for deletion"},
    ]
    assert "still running" in note
    assert fake.states == []
    assert fake.deleted == ["Pod hr/geo-1"]
    assert fake.created == ["Pod hr/geo-1"]  # a terminating pod is deleted and created again


# Refusals: "no change" only when the real cluster would refuse in the same way


def test_a_not_found_on_a_kind_m3_could_read_is_no_change():
    fake = FakeCopy(refused(log("DELETE", "/api/v1/namespaces/hr/pods/nope", 404, "Not Found")), states=[{}])
    found, note = effects(fake, {}, "kubectl delete pod nope -n hr")
    assert found == []
    assert note == 'the API server refused it: Error from server (NotFound): pods "nope" not found'


def test_a_not_found_on_a_kind_m3_couldnt_read_cannot_tell():
    line = log(
        "DELETE", "/apis/apiregistration.k8s.io/v1/apiservices/v1beta1.metrics.k8s.io", 404, "Not Found"
    )
    fake = FakeCopy(refused(line), states=[{}])
    fake.unread_kinds.add("APIService")
    with pytest.raises(CannotTell, match="APIService"):
        effects(fake, {}, "kubectl delete apiservice v1beta1.metrics.k8s.io")


def test_a_not_found_object_that_is_on_the_real_cluster_is_named():
    webhook = obj("MutatingWebhookConfiguration", "gate", "", "admissionregistration.k8s.io/v1")
    missing = {key_of(webhook): webhook}
    path = "/apis/admissionregistration.k8s.io/v1/mutatingwebhookconfigurations/"
    command = "kubectl delete mutatingwebhookconfiguration "
    fake = FakeCopy(refused(log("DELETE", path + "gate", 404, "Not Found")), states=[{}])
    fake.api_paths[webhook["apiVersion"] + " " + webhook["kind"]] = ("mutatingwebhookconfigurations", False)
    fake.incomplete_kinds.add(webhook["kind"])
    with pytest.raises(CannotTell, match="MutatingWebhookConfiguration /gate is on the cluster") as raised:
        effects(fake, {}, command + "gate", missing)
    assert not isinstance(raised.value, WrongCommand)  # a human is asked
    # Another name isn't on the cluster either: nothing changes.
    fake.respond = refused(log("DELETE", path + "other", 404, "Not Found"))
    fake.states = [{}]
    assert effects(fake, {}, command + "other", missing)[0] == []


def test_ignore_not_found_doesnt_hide_an_object_that_is_on_the_real_cluster():
    webhook = obj("MutatingWebhookConfiguration", "gate", "", "admissionregistration.k8s.io/v1")
    path = "/apis/admissionregistration.k8s.io/v1/mutatingwebhookconfigurations/gate"
    fake = FakeCopy(lambda args: (0, "", log("GET", path, 404, "Not Found")))
    fake.api_paths[webhook["apiVersion"] + " " + webhook["kind"]] = ("mutatingwebhookconfigurations", False)
    with pytest.raises(CannotTell, match="is on the cluster"):
        command = "kubectl delete mutatingwebhookconfiguration gate --ignore-not-found"
        effects(fake, {}, command, {key_of(webhook): webhook})


@pytest.mark.parametrize(
    "line, same_on_real_cluster",
    [
        (log("POST", "/apis/apps/v1/namespaces/hr/deployments", 409, "Conflict"), True),  # already exists
        (
            log("PUT", "/apis/apps/v1/namespaces/hr/deployments/geo", 409, "Conflict"),
            False,
        ),  # versions differ
        (log("PATCH", "/apis/apps/v1/namespaces/hr/deployments/geo", 422, "Unprocessable Entity"), True),
        (log("DELETE", "/api/v1/namespaces/kube-system", 403, "Forbidden"), False),
    ],
)
def test_only_a_refusal_the_real_cluster_would_repeat_is_no_change(line, same_on_real_cluster):
    fake = FakeCopy(refused(line, last="error: refused"), states=[{}])
    command = "kubectl annotate deploy geo note=x -n hr"
    if same_on_real_cluster:
        assert effects(fake, {}, command) == ([], "the API server refused it: error: refused")
    else:
        with pytest.raises(CannotTell, match="HTTP"):
            effects(fake, {}, command)


def test_a_command_kubectl_refuses_itself_cannot_tell():
    fake = FakeCopy(refused(last="error: The --replicas=COUNT flag is required"), states=[{}])
    with pytest.raises(WrongCommand, match="before asking the API server"):
        effects(fake, {}, "kubectl scale deploy geo --replicas=-1 -n hr")


def test_refused_requests_reads_each_error_status_from_kubectls_log():
    text = "\n".join(
        [
            log("GET", "/apis/apps/v1/namespaces/hr/deployments/geo", 200, "OK"),
            log(
                "PATCH",
                "/apis/apps/v1/namespaces/hr/deployments/geo?fieldManager=kubectl-patch",
                422,
                "Unprocessable Entity",
            ),
            'The Deployment "geo" is invalid: spec.replicas: Invalid value: -1',
        ]
    )
    url = "https://127.0.0.1:26443/apis/apps/v1/namespaces/hr/deployments/geo?fieldManager=kubectl-patch"
    assert refused_requests(text) == [(422, "PATCH", url)]
    assert refused_requests("error: The --replicas=COUNT flag is required") == []


@pytest.mark.parametrize(
    "path, kind",
    [
        ("/api/v1/namespaces/hr/pods/geo-1", "Pod"),
        ("/apis/apps/v1/namespaces/hr/deployments?fieldManager=kubectl-create", "Deployment"),
        ("/api/v1/namespaces/hr", "Namespace"),
        ("/apis/apiregistration.k8s.io/v1/apiservices/v1beta1.metrics.k8s.io", "APIService"),
        ("/apis/example.com/v1/widgets/w", None),
        ("/version", None),
    ],
)
def test_kind_of_reads_the_resource_from_a_request_url(path, kind):
    assert kind_of(FakeCopy(), "https://127.0.0.1:26443" + path) == kind


# Searches: on a kind the copy holds only partly, they may miss some


@pytest.mark.parametrize(
    "path, named",
    [
        ("/api/v1/namespaces/hr/pods/geo-1", True),
        ("/api/v1/nodes/w1", True),
        ("/api/v1/namespaces/hr", True),
        ("/api/v1/namespaces/hr/pods?fieldSelector=metadata.name%3Dgeo-1&watch=true", True),
        ("/api/v1/namespaces/hr/pods?limit=500", False),
        ("/api/v1/pods?fieldSelector=spec.nodeName%3Dw1&limit=500", False),
        ("/apis/apps/v1/namespaces/hr/deployments?labelSelector=app%3Dgeo", False),
    ],
)
def test_a_request_names_an_object_or_searches(path, named):
    assert names_an_object("https://127.0.0.1:26443" + path) is named


SEARCH = log("GET", "/api/v1/namespaces/hr/pods?limit=500", 200, "OK")


@pytest.mark.parametrize("command", ["kubectl delete pods --all -n hr", "kubectl label pods --all a=b -n hr"])
def test_a_search_on_a_kind_the_copy_doesnt_hold_completely_cannot_tell(command):
    fake = FakeCopy(respond=lambda args: (0, "", SEARCH), states=[{}])
    assert effects(fake, {}, command)[0] == []  # the copy holds every pod: there is none
    fake = FakeCopy(respond=lambda args: (0, "", SEARCH), states=[{}])
    fake.incomplete_kinds.add("Pod")
    with pytest.raises(CannotTell, match="doesn't hold every Pod"):
        effects(fake, {}, command)


def test_a_drain_that_times_out_still_counts_as_a_search():
    pod, node = obj("Pod", "geo-1"), obj("Node", "w1", namespace="")
    search = log("GET", "/api/v1/pods?fieldSelector=spec.nodeName%3Dw1&limit=500", 200, "OK")

    def respond(args):
        raise subprocess.TimeoutExpired(args, 20, stderr=search.encode())

    before = state_of(pod, node)
    fake = FakeCopy(respond=respond, states=[state_of(node), before])
    fake.incomplete_kinds.add("Pod")
    with pytest.raises(CannotTell, match="doesn't hold every Pod"):
        effects(fake, before, "kubectl drain w1 --force")
    assert fake.created == ["Pod hr/geo-1"]  # the copy was put back first


def test_a_command_that_names_its_object_is_fine_when_the_copy_misses_others():
    fake = FakeCopy(
        respond=lambda args: (0, "pod/geo-1\n", log("DELETE", "/api/v1/namespaces/hr/pods/geo-1", 200, "OK"))
    )
    fake.incomplete_kinds.add("Pod")
    found, _ = effects(fake, state_of(obj("Pod", "geo-1")), "kubectl delete pod geo-1 -n hr")
    assert found == [{"object": "Pod hr/geo-1", "action": "deleted"}]


def test_the_delete_rules_also_find_objects_that_are_not_on_the_copy():
    state = state_of(obj("Namespace", "hr", namespace=""), obj("Node", "w1", namespace=""), deployment("geo"))
    by_owner = obj("Pod", "geo-1", owner=("Deployment", "geo"))
    by_node = pod_on("w1", "lone", owner=None)
    missing = state_of(by_owner, by_node)

    def deleted_by(command, name):
        fake = FakeCopy(respond=lambda args: (0, name + "\n", ""))
        return deleted_names(effects(fake, state, command, missing)[0])

    assert "Pod hr/geo-1" in deleted_by("kubectl delete namespace hr", "namespace/hr")
    assert "Pod hr/geo-1" in deleted_by("kubectl delete deployment geo -n hr", "deployment.apps/geo")
    assert "Pod hr/lone" in deleted_by("kubectl delete node w1", "node/w1")


# The three delete rules


def test_delete_lists_what_it_deletes_and_owned_objects_go_with_their_owner():
    state = state_of(
        deployment("geo"),
        obj("ReplicaSet", "geo-1", api_version="apps/v1", owner=("Deployment", "geo")),
        obj("Pod", "geo-1-a", owner=("ReplicaSet", "geo-1")),
        obj("Pod", "other"),
    )
    fake = FakeCopy(lambda args: (0, "deployment.apps/geo\n", ""))
    found, note = effects(fake, state, "kubectl delete deploy geo -n hr")
    assert found == [
        {"object": "Deployment hr/geo", "action": "deleted"},
        {
            "object": "ReplicaSet hr/geo-1",
            "action": "deleted",
            "because": "its owner Deployment hr/geo is deleted",
        },
        {
            "object": "Pod hr/geo-1-a",
            "action": "deleted",
            "because": "its owner ReplicaSet hr/geo-1 is deleted",
        },
    ]
    assert note == ""


def test_cascade_orphan_keeps_what_the_deleted_object_owns():
    state = state_of(
        deployment("geo"), obj("ReplicaSet", "geo-1", api_version="apps/v1", owner=("Deployment", "geo"))
    )
    fake = FakeCopy(lambda args: (0, "deployment.apps/geo\n", ""))
    found, _ = effects(fake, state, "kubectl delete deploy geo -n hr --cascade=orphan")
    assert found == [{"object": "Deployment hr/geo", "action": "deleted"}]


def test_deleting_a_namespace_deletes_everything_in_it():
    state = state_of(
        obj("Namespace", "hr", namespace=""),
        obj("Pod", "geo-1"),
        obj("Pod", "web", namespace="shop"),
        obj("Node", "w1", namespace=""),
    )
    fake = FakeCopy(lambda args: (0, "namespace/hr\n", ""))
    found, _ = effects(fake, state, "kubectl delete namespace hr")
    assert found == [
        {"object": "Namespace /hr", "action": "deleted"},
        {"object": "Pod hr/geo-1", "action": "deleted", "because": "its namespace hr is deleted"},
    ]


def pod_on(node, name, owner=("ReplicaSet", "geo-1"), tolerations=None):
    result = obj("Pod", name, owner=owner)
    result["spec"] = {"nodeName": node, "tolerations": tolerations or []}
    return result


def deleted_names(found):
    names = []
    for effect in found:
        if effect["action"] == "deleted":
            names.append(effect["object"])
    return names


def test_a_deleted_node_takes_its_pods_but_not_its_daemon_set_pods():
    state = state_of(
        obj("Node", "worker", namespace=""),
        pod_on("worker", "geo-1-a"),
        pod_on("worker", "agent-1", owner=("DaemonSet", "agent")),
        pod_on("other", "geo-1-b"),
    )
    found = [{"object": "Node /worker", "action": "deleted"}]
    add_deletions(found, state, orphan=False)
    assert deleted_names(found) == ["Node /worker", "Pod hr/geo-1-a"]
    assert found[1]["because"] == "its node worker is deleted"


def taint_effect(field, before, after):
    return {
        "object": "Node /worker",
        "action": "changed",
        "changes": [{"field": field, "before": before, "after": after}],
    }


NO_EXECUTE = {"key": "maintenance", "value": "true", "effect": "NoExecute"}


def test_a_no_execute_taint_takes_the_pods_that_dont_tolerate_it():
    state = state_of(
        obj("Node", "worker", namespace=""),
        pod_on("worker", "plain"),
        pod_on("worker", "all", tolerations=[{"operator": "Exists"}]),
        pod_on("worker", "same", tolerations=[NO_EXECUTE]),
        pod_on("worker", "value", tolerations=[{"key": "maintenance", "value": "false"}]),
        pod_on("worker", "other", tolerations=[{"key": "x", "operator": "Exists"}]),
        pod_on("worker", "later", tolerations=[{"operator": "Exists", "tolerationSeconds": 300}]),
    )
    found = [taint_effect("spec.taints", "(none)", [NO_EXECUTE])]
    add_deletions(found, state, orphan=False)
    assert deleted_names(found) == ["Pod hr/plain", "Pod hr/value", "Pod hr/other", "Pod hr/later"]
    assert found[1]["because"] == "it doesn't tolerate node worker's new taint maintenance"


def test_other_taints_and_node_changes_take_no_pod():
    node = obj("Node", "worker", namespace="")
    node["spec"]["taints"] = [NO_EXECUTE]
    state = state_of(node, pod_on("worker", "plain"))
    no_schedule = {"key": "a", "effect": "NoSchedule"}
    for effect in [
        taint_effect("spec.unschedulable", "(none)", True),
        taint_effect("spec.taints", [NO_EXECUTE], [no_schedule, NO_EXECUTE]),  # NO_EXECUTE isn't new
        taint_effect("spec.taints", [NO_EXECUTE], "(none)"),
    ]:
        found = [effect]
        add_deletions(found, state, orphan=False)
        assert deleted_names(found) == []


def test_a_changed_taint_counts_as_new():
    node = obj("Node", "worker", namespace="")
    node["spec"]["taints"] = [{"key": "a", "effect": "NoSchedule"}]
    state = state_of(node, pod_on("worker", "plain"))
    found = [taint_effect("spec.taints[0].effect", "NoSchedule", "NoExecute")]
    add_deletions(found, state, orphan=False)
    assert deleted_names(found) == ["Pod hr/plain"]
    assert node["spec"]["taints"][0]["effect"] == "NoSchedule"  # the state itself is not changed


def test_an_object_only_marked_for_deletion_counts_as_deleted():
    found = [
        {
            "object": "PersistentVolumeClaim hr/data",
            "action": "changed",
            "changes": [
                {"field": "metadata.deletionTimestamp", "before": "(none)", "after": "2026-12-17T00:00:00Z"}
            ],
        }
    ]
    add_deletions(found, {}, orphan=False)
    assert found == [
        {
            "object": "PersistentVolumeClaim hr/data",
            "action": "deleted",
            "because": "it is marked for deletion",
        }
    ]


def test_a_deleted_name_found_in_two_namespaces_is_decided_by_a_real_run():
    before = state_of(obj("Pod", "web", namespace="hr"), obj("Pod", "web", namespace="shop"))

    def respond(args):
        if "--dry-run=server" in args:
            return 0, "pod/web\npod/web\n", ""  # -o name doesn't say which namespace
        return 0, "", ""

    fake = FakeCopy(respond, states=[{}, before, before])
    found, _ = effects(fake, before, "kubectl delete pods -l app=web -A")
    assert found == [
        {"object": "Pod hr/web", "action": "deleted"},
        {"object": "Pod shop/web", "action": "deleted"},
    ]
    assert fake.created == ["Pod hr/web", "Pod shop/web"]


# The user's own rules (user_rules.py)

DENIED = (
    "persistentvolumeclaims \"data\" is forbidden: ValidatingAdmissionPolicy 'm3-rule-keep-claims' with "
    "binding 'm3-rule-keep-claims' denied request: claims are never deleted"
)


def test_a_dry_run_that_a_users_rule_refuses_is_a_broken_rule():
    line = log("DELETE", "/api/v1/namespaces/hr/persistentvolumeclaims/data", 422, "Unprocessable Entity")
    for command in ["kubectl delete pvc data -n hr", "kubectl label pvc data a=b -n hr"]:
        fake = FakeCopy(respond=refused(line, last="Error from server: " + DENIED))
        with pytest.raises(UserRuleBroken, match="keep-claims: claims are never deleted"):
            effects(fake, {}, command)


def test_a_real_run_that_a_users_rule_refuses_in_part_is_put_back_first():
    before = state_of(deployment("geo", 1), deployment("rate", 1))
    after = state_of(deployment("geo", 2), deployment("rate", 1))
    fake = FakeCopy(respond=refused(last="error: " + DENIED), states=[after, before])
    with pytest.raises(UserRuleBroken):
        effects(fake, before, "kubectl rollout restart deploy -n hr")
    assert ("Deployment hr/geo", "") in fake.replaced


def test_a_deletion_the_delete_rules_add_is_checked_against_the_users_rules():
    state = state_of(obj("Namespace", "hr", namespace=""), obj("PersistentVolumeClaim", "data"))
    fake = FakeCopy(respond=lambda args: (0, "namespace/hr", ""))
    fake.user_rules = True
    found, _ = effects(fake, state, "kubectl delete namespace hr")
    assert objects_in(found) == ["Namespace /hr", "PersistentVolumeClaim hr/data"]
    assert fake.asked == ["DELETE PersistentVolumeClaim hr/data?dryRun=All"]
    with pytest.raises(CannotTell, match="PersistentVolumeClaim hr/more"):  # the copy can't be asked
        effects(fake, state, "kubectl delete namespace hr", state_of(obj("PersistentVolumeClaim", "more")))
    fake.protected = ["PersistentVolumeClaim hr/data"]
    with pytest.raises(UserRuleBroken):
        effects(fake, state, "kubectl delete namespace hr")


def test_a_command_that_reaches_m3s_own_rules_on_the_copy_stops_the_copy():
    rule = obj("ValidatingAdmissionPolicy", "m3-rule-keep-claims", namespace="")
    fake = FakeCopy(respond=lambda args: (0, "validatingadmissionpolicy/m3-rule-keep-claims", ""))
    fake.user_rules = True
    with pytest.raises(CopyError, match="rules M3 put on the copy"):
        effects(fake, state_of(rule), "kubectl delete validatingadmissionpolicy --all")


def test_a_refusal_kubectl_had_no_time_to_explain_cant_be_told():
    before = state_of(deployment("geo", 1))
    after = state_of(deployment("geo", 2))
    line = log("POST", "/api/v1/namespaces/hr/pods/geo-1/eviction", 422, "Unprocessable Entity")

    def respond(args):
        raise subprocess.TimeoutExpired(args, 20, stderr=line.encode())

    fake = FakeCopy(respond=respond, states=[after, before])
    fake.user_rules = True
    with pytest.raises(CannotTell, match="HTTP 422 to POST"):
        effects(fake, before, "kubectl rollout restart deploy -n hr")


# The real copy (Linux, with the binaries; skipped otherwise)

COPY_BIN = os.environ.get("ARGUS_M3_COPY_BIN", "")


def small_snapshot():
    """A namespace with a deployment, its ReplicaSet and a volume claim. The pod is created on the copy
    (geo_pod): the API server fills in a pod's defaults, and a pod read from a real cluster has them."""
    containers = [{"name": "geo", "image": "example.invalid/geo:1"}]
    labels = {"app": "geo"}
    namespace = {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "hr"}}
    account = {
        "apiVersion": "v1",
        "kind": "ServiceAccount",
        "metadata": {"name": "default", "namespace": "hr"},
    }
    geo = {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": "geo", "namespace": "hr", "uid": "uid-geo"},
        "spec": {
            "replicas": 2,
            "selector": {"matchLabels": labels},
            "template": {"metadata": {"labels": labels}, "spec": {"containers": containers}},
        },
    }
    replica_set = {
        "apiVersion": "apps/v1",
        "kind": "ReplicaSet",
        "metadata": {
            "name": "geo-1",
            "namespace": "hr",
            "uid": "uid-geo-1",
            "ownerReferences": [
                {"apiVersion": "apps/v1", "kind": "Deployment", "name": "geo", "uid": "uid-geo"}
            ],
        },
        "spec": {
            "replicas": 2,
            "selector": {"matchLabels": labels},
            "template": {"metadata": {"labels": labels}, "spec": {"containers": containers}},
        },
    }
    claim = {
        "apiVersion": "v1",
        "kind": "PersistentVolumeClaim",
        "metadata": {"name": "data", "namespace": "hr", "finalizers": ["kubernetes.io/pvc-protection"]},
        "spec": {"accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": "1Gi"}}},
    }
    return [namespace, account, geo, replica_set, claim]


def geo_pod(replica_set_uid):
    """A pod of ReplicaSet geo-1 that uses the claim "data"."""
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": "geo-1-a",
            "namespace": "hr",
            "labels": {"app": "geo"},
            "ownerReferences": [
                {"apiVersion": "apps/v1", "kind": "ReplicaSet", "name": "geo-1", "uid": replica_set_uid}
            ],
        },
        "spec": {
            "containers": [{"name": "geo", "image": "example.invalid/geo:1"}],
            "volumes": [{"name": "data", "persistentVolumeClaim": {"claimName": "data"}}],
        },
    }


def objects_in(found):
    names = []
    for effect in found:
        assert effect["action"] == "deleted"
        names.append(effect["object"])
    return sorted(names)


@pytest.mark.skipif(sys.platform != "linux" or COPY_BIN == "", reason="needs Linux and ARGUS_M3_COPY_BIN")
def test_effects_on_a_real_copy(tmp_path):
    the_copy = ClusterCopy(COPY_BIN, str(tmp_path / "copy"), namespace="hr")
    the_copy.start()
    try:
        assert the_copy.load(small_snapshot()) == []
        replica_set_uid = the_copy.state()["ReplicaSet hr/geo-1"]["metadata"]["uid"]
        created = the_copy.kubectl(["create", "-f", "-"], json.dumps(geo_pod(replica_set_uid)))
        assert created.returncode == 0
        state = the_copy.state()

        found, _ = effects(the_copy, state, "kubectl delete pvc data")  # in use, and held by a finalizer
        assert found == [{"object": "PersistentVolumeClaim hr/data", "action": "deleted"}]

        found, _ = effects(the_copy, state, "kubectl delete deploy geo")
        assert objects_in(found) == ["Deployment hr/geo", "Pod hr/geo-1-a", "ReplicaSet hr/geo-1"]

        found, _ = effects(the_copy, state, "kubectl delete namespace hr")
        for key in ["Namespace /hr", "Deployment hr/geo", "Pod hr/geo-1-a", "PersistentVolumeClaim hr/data"]:
            assert key in objects_in(found)

        found, _ = effects(the_copy, state, "kubectl scale deploy geo --replicas=0")
        assert found == [
            {
                "object": "Deployment hr/geo",
                "action": "changed",
                "changes": [{"field": "spec.replicas", "before": 2, "after": 0}],
            }
        ]
        assert diff_states(state, the_copy.state()) == []  # the real run was put back

        found, note = effects(the_copy, state, "kubectl delete pod nope")
        assert found == []
        assert note.startswith("the API server refused it")

        found, note = effects(the_copy, state, "kubectl create deployment geo --image=example.invalid/geo:1")
        assert found == []
        assert "already exists" in note

        with pytest.raises(CannotTell, match="HTTP 403"):
            effects(the_copy, state, "kubectl delete namespace kube-system")
    finally:
        the_copy.stop()


@pytest.mark.skipif(sys.platform != "linux" or COPY_BIN == "", reason="needs Linux and ARGUS_M3_COPY_BIN")
def test_a_pod_the_real_copy_refuses_is_not_forgotten(tmp_path):
    refused_pod = geo_pod("uid-geo-1")
    refused_pod["spec"]["serviceAccountName"] = "gone"  # the API server refuses a pod without its account
    snapshot = small_snapshot() + [refused_pod]
    the_copy = ClusterCopy(COPY_BIN, str(tmp_path / "copy"), namespace="hr")
    the_copy.start()
    try:
        assert len(the_copy.load(snapshot)) == 1
        state = the_copy.state()
        missing = not_on_copy(snapshot, state)
        assert list(missing) == ["Pod hr/geo-1-a"]

        for command in [
            "kubectl delete pods --all",
            "kubectl delete pods -l app=geo",
            "kubectl label pods --all a=b",
        ]:
            with pytest.raises(CannotTell, match="doesn't hold every Pod"):
                effects(the_copy, state, command, missing)

        for command in [
            "kubectl delete namespace hr",
            "kubectl delete deploy geo",
            "kubectl delete rs --all",
        ]:
            found, _ = effects(the_copy, state, command, missing)
            assert "Pod hr/geo-1-a" in objects_in(found)

        found, _ = effects(the_copy, state, "kubectl label deploy geo a=b", missing)
        assert [effect["object"] for effect in found] == ["Deployment hr/geo"]
    finally:
        the_copy.stop()


@pytest.mark.skipif(sys.platform != "linux" or COPY_BIN == "", reason="needs Linux and ARGUS_M3_COPY_BIN")
def test_a_drained_pod_is_put_back_next_to_a_quota_that_would_refuse_it(tmp_path):
    node = {"apiVersion": "v1", "kind": "Node", "metadata": {"name": "w1"}}
    quota = {
        "apiVersion": "v1",
        "kind": "ResourceQuota",
        "metadata": {"name": "q", "namespace": "hr"},
        "spec": {"hard": {"memory": "1Gi"}},
        "status": {"hard": {"memory": "1Gi"}, "used": {"memory": "0"}},
    }
    the_copy = ClusterCopy(COPY_BIN, str(tmp_path / "copy"), namespace="hr")
    the_copy.start()
    try:
        assert the_copy.load(small_snapshot() + [node]) == []
        pod = geo_pod(the_copy.state()["ReplicaSet hr/geo-1"]["metadata"]["uid"])
        pod["metadata"]["ownerReferences"][0]["controller"] = True
        pod["spec"]["nodeName"] = "w1"
        assert the_copy.create(pod)[0] == 201
        assert the_copy.load([quota]) == []
        state = the_copy.state()

        found, _ = effects(the_copy, state, "kubectl drain w1 --ignore-daemonsets")
        deleted = [effect["object"] for effect in found if effect["action"] == "deleted"]
        assert deleted == ["Pod hr/geo-1-a"]
        assert diff_states(state, the_copy.state()) == []
    finally:
        the_copy.stop()
