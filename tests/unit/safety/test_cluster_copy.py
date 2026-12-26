import copy
import json
import os
import socket
import subprocess
import sys
import time

import pytest

from argus.safety.effects import cluster_copy
from argus.safety.effects.cluster_copy import (
    ClusterCopy,
    CopyError,
    clean,
    keep_job_labels,
    key_of,
    read_snapshot,
    served_by_a_pod,
)


def pod(name, namespace="hr", owner=None, status=None):
    obj = {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "namespace": namespace}, "spec": {}}
    if owner is not None:
        obj["metadata"]["ownerReferences"] = [{"kind": "ReplicaSet", "name": owner, "uid": "real-uid"}]
    if status is not None:
        obj["status"] = status
    return obj


# Plain helpers


def test_key_of_names_namespaced_and_cluster_wide_objects():
    assert key_of(pod("geo-1")) == "Pod hr/geo-1"
    assert key_of({"kind": "Node", "metadata": {"name": "w1"}}) == "Node /w1"


def test_clean_removes_what_the_real_cluster_set_and_keeps_the_rest():
    obj = pod("geo-1", status={"phase": "Running"})
    obj["metadata"].update({"uid": "u", "resourceVersion": "9", "finalizers": ["x"], "labels": {"a": "b"}})
    cleaned = clean(obj)
    assert cleaned["metadata"] == {
        "name": "geo-1",
        "namespace": "hr",
        "finalizers": ["x"],
        "labels": {"a": "b"},
    }
    assert "status" not in cleaned
    assert obj["metadata"]["uid"] == "u"  # the original is untouched


def test_webhooks_and_aggregated_apis_are_served_by_a_pod():
    assert served_by_a_pod({"kind": "ValidatingWebhookConfiguration", "metadata": {"name": "w"}})
    assert served_by_a_pod({"kind": "APIService", "spec": {"service": {"name": "metrics-server"}}})
    assert not served_by_a_pod({"kind": "APIService", "spec": {"group": "apps"}})  # local
    assert not served_by_a_pod(pod("geo-1"))


# Reading the snapshot (read-only, always with --context)


class FakeRealCluster:
    """Answers the read commands read_snapshot sends, and records them."""

    def __init__(self, fail_combined=False, fail_type=None):
        self.calls = []
        self.fail_combined = fail_combined
        self.fail_type = fail_type

    def __call__(self, args):
        self.calls.append(args)
        if args[2] == "api-resources":
            return 0, "pods\nevents\nsecrets\napiservices.apiregistration.k8s.io\npods.metrics.k8s.io\n", ""
        if args[3] == "apiservices":
            items = [{"kind": "APIService", "spec": {"group": "metrics.k8s.io", "service": {"name": "m"}}}]
            return 0, json.dumps({"items": items}), ""
        if args[3] == "secrets":
            return 0, "hr\tdb\tOpaque\t\nhr\ttok\tkubernetes.io/service-account-token\tbuilder\n", ""
        if "," in args[3] and self.fail_combined:
            return 1, "", "forbidden"
        if args[3] == self.fail_type:
            return 1, "", "forbidden: " + args[3]
        if "," in args[3]:
            return (
                0,
                json.dumps({"items": [pod("geo-1"), {"kind": "APIService", "metadata": {"name": "v1."}}]}),
                "",
            )
        return 0, json.dumps({"items": [pod("geo-" + args[3])]}), ""


def test_read_snapshot_reads_every_type_in_one_call_and_secrets_without_data():
    cluster = FakeRealCluster()
    snapshot = read_snapshot("kind-kind", cluster)
    assert len(snapshot["objects"]) == 4
    assert snapshot["served_by_pods"] == ["pods.metrics.k8s.io"]
    assert snapshot["unread"] == {}
    secrets = snapshot["objects"][2:]
    assert secrets[0] == {
        "apiVersion": "v1",
        "kind": "Secret",
        "type": "Opaque",
        "metadata": {"namespace": "hr", "name": "db"},
    }
    assert secrets[1]["metadata"]["annotations"] == {"kubernetes.io/service-account.name": "builder"}
    for secret in secrets:
        assert "data" not in secret
    for args in cluster.calls:
        assert args[:2] == ["--context", "kind-kind"]
        assert args[2] in ["api-resources", "get"]
    combined = cluster.calls[2]
    assert combined[3] == "pods,apiservices.apiregistration.k8s.io"  # no events, secrets or metrics


def test_read_snapshot_falls_back_to_one_call_per_type_and_reports_unread_types():
    cluster = FakeRealCluster(fail_combined=True, fail_type="apiservices.apiregistration.k8s.io")
    snapshot = read_snapshot("kind-kind", cluster)
    assert snapshot["read"] == ["pods", "secrets"]
    assert list(snapshot["unread"]) == ["apiservices.apiregistration.k8s.io"]


def test_read_snapshot_fails_if_the_cluster_cant_list_its_types():
    def broken(args):
        return 1, "", "connection refused"

    with pytest.raises(CopyError, match="resource types"):
        read_snapshot("kind-kind", broken)


def test_context_namespace_is_the_contexts_own_or_default():
    calls = []

    def kubeconfig_with(namespace):
        def run(args):
            calls.append(args)
            return 0, namespace, ""

        return run

    assert cluster_copy.context_namespace("kind-kind", kubeconfig_with("hr")) == "hr"
    assert cluster_copy.context_namespace("kind-kind", kubeconfig_with("")) == "default"
    assert calls[0][:5] == ["config", "view", "--minify", "--context", "kind-kind"]


def test_context_namespace_fails_closed():
    def broken(args):
        return 1, "", "context not found"

    with pytest.raises(CopyError, match="namespace"):
        cluster_copy.context_namespace("nope", broken)


def test_the_copys_kubeconfig_uses_the_real_contexts_namespace(tmp_path, monkeypatch):
    monkeypatch.setattr(
        cluster_copy.subprocess,
        "run",
        lambda command, **kwargs: subprocess.CompletedProcess(command, 0, "", ""),
    )
    ClusterCopy("bin", str(tmp_path), namespace="hr")._write_keys_and_kubeconfig()
    assert "    namespace: hr\n" in (tmp_path / "kubeconfig").read_text()


# The copy's kubectl never leaves the copy


def test_kubectl_on_the_copy_uses_only_the_copys_kubeconfig(monkeypatch):
    seen = {}

    def fake_run(command, **kwargs):
        seen["command"] = command
        seen["env"] = kwargs["env"]
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(cluster_copy.subprocess, "run", fake_run)
    ClusterCopy("bin", "/work", kubectl_path="kubectl").kubectl(["get", "pods", "-n", "hr"])
    assert seen["command"] == ["kubectl", "get", "pods", "-n", "hr"]
    assert seen["env"]["KUBECONFIG"] == "/work/kubeconfig"
    assert seen["env"]["HOME"] == "/work/home"


@pytest.mark.parametrize(
    "args",
    [
        ["get", "pods", "--kubeconfig", "/root/.kube/config"],
        ["get", "pods", "--server=https://10.0.0.1:6443"],
        ["get", "pods", "-s", "https://10.0.0.1:6443"],
        ["get", "pods", "-shttps://10.0.0.1:6443"],
        ["--context", "kind-kind", "get", "pods"],
        ["get", "pods", "--token=abc"],
    ],
)
def test_kubectl_on_the_copy_refuses_connection_flags(args):
    with pytest.raises(CopyError, match="would leave the copy"):
        ClusterCopy("bin", "/work").kubectl(args)


def test_flags_after_a_double_dash_belong_to_the_containers_command(monkeypatch):
    monkeypatch.setattr(
        cluster_copy.subprocess,
        "run",
        lambda command, **kwargs: subprocess.CompletedProcess(command, 0, "", ""),
    )
    proc = ClusterCopy("bin", "/work").kubectl(["exec", "geo-1", "-n", "hr", "--", "ls", "-s"])
    assert proc.returncode == 0


def test_start_fails_closed_when_the_binaries_are_missing(tmp_path):
    with pytest.raises(CopyError, match="not found"):
        ClusterCopy(str(tmp_path / "no-bin"), str(tmp_path / "work")).start()


def test_start_refuses_a_port_that_is_in_use(tmp_path):
    for name in ["etcd", "kube-apiserver"]:
        (tmp_path / name).write_text("")
    with socket.socket() as other_program:
        other_program.bind(("127.0.0.1", 0))
        other_program.listen()
        port = other_program.getsockname()[1]
        with pytest.raises(CopyError, match="port " + str(port) + " is in use"):
            ClusterCopy(str(tmp_path), str(tmp_path / "work"), port=port).start()


# Loading: owners first, retries, put-backs, status


class FakeCopy(ClusterCopy):
    """A ClusterCopy whose API is a dict in memory, so load() can be tested without servers."""

    def __init__(self):
        super().__init__("bin", "/work")
        self.objects = {}
        self.calls = []
        self.next_uid = 0

    def read_api_paths(self):
        self.api_paths = {
            "v1 Namespace": ("namespaces", False),
            "v1 ServiceAccount": ("serviceaccounts", True),
            "v1 Pod": ("pods", True),
            "apps/v1 ReplicaSet": ("replicasets", True),
            "v1 Node": ("nodes", False),
            "v1 ResourceQuota": ("resourcequotas", True),
        }

    def kubectl(self, args, stdin_text=None, timeout_s=60):
        return subprocess.CompletedProcess(args, 0, "", "")

    def refuse(self, method, path, body):
        """Override in a test to make the fake API server refuse a request."""
        return None

    def api(self, method, path, body=None):
        self.calls.append((method, path))
        refusal = self.refuse(method, path, body)
        if refusal is not None:
            return refusal
        if method == "POST":
            item = path + "/" + body["metadata"]["name"]
            if item in self.objects:
                return 409, {"reason": "AlreadyExists"}
            stored = copy.deepcopy(body)
            stored.pop("status", None)
            self.next_uid += 1
            stored["metadata"]["uid"] = "copy-uid-" + str(self.next_uid)
            stored["metadata"]["resourceVersion"] = "1"
            self.objects[item] = stored
            return 201, copy.deepcopy(stored)
        item = path
        if path.endswith("/status"):
            item = path[: -len("/status")]
        if item not in self.objects:
            return 404, {"message": "not found"}
        if method == "GET":
            return 200, copy.deepcopy(self.objects[item])
        if method == "DELETE":
            if self.objects[item]["metadata"].get("finalizers"):
                self.objects[item]["metadata"]["deletionTimestamp"] = "2026-12-22T00:00:00Z"
            else:
                del self.objects[item]
            return 200, {}
        stored = copy.deepcopy(body)
        stored["metadata"]["uid"] = self.objects[item]["metadata"]["uid"]
        self.objects[item] = stored
        return 200, copy.deepcopy(stored)


def replica_set(name):
    return {
        "apiVersion": "apps/v1",
        "kind": "ReplicaSet",
        "metadata": {"name": name, "namespace": "hr"},
        "spec": {},
    }


def test_an_owner_is_created_first_and_its_new_uid_is_used():
    fake = FakeCopy()
    errors = fake.load([pod("geo-1", owner="geo-rs"), replica_set("geo-rs")])
    assert errors == []
    rs_uid = fake.objects["/apis/apps/v1/namespaces/hr/replicasets/geo-rs"]["metadata"]["uid"]
    pod_refs = fake.objects["/api/v1/namespaces/hr/pods/geo-1"]["metadata"]["ownerReferences"]
    assert pod_refs[0]["uid"] == rs_uid


def test_a_failed_object_is_tried_again_after_others_are_created():
    fake = FakeCopy()

    def needs_service_account(method, path, body):
        if (
            method == "POST"
            and path.endswith("/pods")
            and "/api/v1/namespaces/hr/serviceaccounts/default" not in fake.objects
        ):
            return 403, {"message": "serviceaccount default not found"}
        return None

    fake.refuse = needs_service_account
    sa = {"apiVersion": "v1", "kind": "ServiceAccount", "metadata": {"name": "default", "namespace": "hr"}}
    assert fake.load([pod("geo-1"), sa]) == []
    assert "/api/v1/namespaces/hr/pods/geo-1" in fake.objects


def test_a_quota_is_loaded_after_the_pods_it_would_refuse():
    fake = FakeCopy()
    quota = {"apiVersion": "v1", "kind": "ResourceQuota", "metadata": {"name": "q", "namespace": "hr"}}
    assert fake.load([quota, pod("geo-1")]) == []
    created = [path for method, path in fake.calls if method == "POST"]
    assert created == ["/api/v1/namespaces/hr/pods", "/api/v1/namespaces/hr/resourcequotas"]


def test_an_object_that_never_loads_is_an_error_and_its_kind_is_incomplete():
    fake = FakeCopy()
    fake.refuse = lambda method, path, body: (422, {"message": "invalid"}) if path.endswith("/pods") else None
    errors = fake.load([pod("geo-1")])
    assert errors == ["Pod hr/geo-1: invalid"]
    assert fake.incomplete_kinds == {"Pod"}


def test_webhooks_are_skipped_and_the_api_servers_own_objects_are_kept():
    fake = FakeCopy()
    webhook = {
        "kind": "MutatingWebhookConfiguration",
        "apiVersion": "admissionregistration.k8s.io/v1",
        "metadata": {"name": "inject"},
    }
    own = {"apiVersion": "v1", "kind": "Service", "metadata": {"name": "kubernetes", "namespace": "default"}}
    errors = fake.load([webhook, own])
    assert errors == ["MutatingWebhookConfiguration /inject: not copied, it is served by a pod"]
    assert fake.incomplete_kinds == {"MutatingWebhookConfiguration"}
    assert fake.calls == []


def test_an_object_the_copy_already_has_is_replaced_with_the_snapshots_version():
    fake = FakeCopy()
    fake.objects["/api/v1/namespaces/default"] = {
        "apiVersion": "v1",
        "kind": "Namespace",
        "metadata": {"name": "default", "uid": "u0", "resourceVersion": "5"},
        "spec": {"finalizers": ["kubernetes"]},
    }
    snapshot_ns = {
        "apiVersion": "v1",
        "kind": "Namespace",
        "metadata": {"name": "default", "labels": {"team": "sre"}},
        "spec": {"finalizers": ["kubernetes"]},
    }
    assert fake.load([snapshot_ns]) == []
    assert fake.objects["/api/v1/namespaces/default"]["metadata"]["labels"] == {"team": "sre"}


def test_a_change_the_api_server_made_on_create_is_put_back():
    fake = FakeCopy()
    real_create = fake.api

    def taint_new_nodes(method, path, body=None):
        if method == "POST" and path == "/api/v1/nodes":
            body = copy.deepcopy(body)
            body["spec"]["taints"] = [{"key": "node.kubernetes.io/not-ready", "effect": "NoSchedule"}]
        return real_create(method, path, body)

    fake.api = taint_new_nodes
    node = {
        "apiVersion": "v1",
        "kind": "Node",
        "metadata": {"name": "w1"},
        "spec": {"podCIDR": "10.244.1.0/24"},
    }
    assert fake.load([node]) == []
    assert fake.objects["/api/v1/nodes/w1"]["spec"] == {"podCIDR": "10.244.1.0/24"}


def test_an_object_already_on_the_copy_is_replaced_and_keeps_its_uid():
    fake = FakeCopy()
    fake.read_api_paths()
    uids = {}
    assert fake.create_in_rounds([pod("geo-1", status={"phase": "Pending"})], uids) == []
    uid = uids["Pod hr/geo-1"]
    assert fake.create_in_rounds([pod("geo-1", status={"phase": "Running"})], uids) == []
    assert uids["Pod hr/geo-1"] == uid
    stored = fake.objects["/api/v1/namespaces/hr/pods/geo-1"]
    assert stored["status"] == {"phase": "Running"}


def test_a_job_keeps_its_labels_and_another_kind_of_job_is_left_alone():
    job = {"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": "j"}, "spec": {}}
    keep_job_labels(job)
    assert job["spec"] == {"manualSelector": True}
    custom = {"apiVersion": "example.com/v1", "kind": "Job", "metadata": {"name": "j"}}
    keep_job_labels(custom)
    assert "spec" not in custom


def test_delete_removes_an_object_even_if_a_finalizer_holds_it():
    fake = FakeCopy()
    held = pod("geo-1")
    held["metadata"]["finalizers"] = ["example.com/wait"]
    fake.load([held, pod("geo-2")])
    fake.delete(held)
    assert list(fake.objects) == ["/api/v1/namespaces/hr/pods/geo-2"]


def test_delete_of_an_object_that_is_already_gone_does_nothing():
    fake = FakeCopy()
    fake.load([pod("geo-2")])
    fake.delete(pod("geo-1"))
    assert list(fake.objects) == ["/api/v1/namespaces/hr/pods/geo-2"]


def test_status_is_written_back_after_the_object_is_created():
    fake = FakeCopy()
    assert fake.load([pod("geo-1", status={"phase": "Running"})]) == []
    assert fake.objects["/api/v1/namespaces/hr/pods/geo-1"]["status"] == {"phase": "Running"}
    assert ("PUT", "/api/v1/namespaces/hr/pods/geo-1/status") in fake.calls


def test_a_kind_without_a_status_path_keeps_status_in_the_object():
    fake = FakeCopy()
    real_api = fake.api

    def no_status_path(method, path, body=None):
        if path.endswith("/status"):
            return 404, {"message": "not found"}
        return real_api(method, path, body)

    fake.api = no_status_path
    assert fake.load([pod("geo-1", status={"phase": "Running"})]) == []
    assert fake.objects["/api/v1/namespaces/hr/pods/geo-1"]["status"] == {"phase": "Running"}


def test_a_connection_that_was_idle_for_long_is_not_used_again(monkeypatch):
    class FakeConnection:
        made = []

        def __init__(self, *args, **kwargs):
            self.closed = False
            FakeConnection.made.append(self)

        def request(self, method, path, body, headers):
            pass

        def getresponse(self):
            return self

        status = 200

        def read(self):
            return b"ok"

        def close(self):
            self.closed = True

    monkeypatch.setattr(cluster_copy.http.client, "HTTPSConnection", FakeConnection)
    the_copy = ClusterCopy("bin", "/work")
    the_copy.api("GET", "/readyz")
    the_copy.api("GET", "/readyz")
    assert len(FakeConnection.made) == 1
    the_copy.last_used = the_copy.last_used - cluster_copy.IDLE_LIMIT_S - 1
    the_copy.api("GET", "/readyz")
    assert [c.closed for c in FakeConnection.made] == [True, False]


# A copy left running by a program that was killed


def write_running(folder, started_by, pid):
    with open(folder / "running.json", "w", encoding="utf-8") as f:
        json.dump({"started_by": started_by, "servers": [pid]}, f)


def server_in(folder):
    """A harmless process whose command line names the folder, as the copy's servers do."""
    program = "import time; time.sleep(60)"
    return subprocess.Popen([sys.executable, "-c", program, str(folder) + "/etcd"])


def test_no_leftover_copy_is_nothing_to_stop(tmp_path):
    ClusterCopy("bin", str(tmp_path))._stop_leftover()
    (tmp_path / "running.json").write_text('{"started_by": 1, "ser', encoding="utf-8")  # cut short
    ClusterCopy("bin", str(tmp_path))._stop_leftover()
    write_running(tmp_path, started_by=1, pid=999999999)  # recorded, but no longer running
    ClusterCopy("bin", str(tmp_path))._stop_leftover()


@pytest.mark.skipif(sys.platform != "linux", reason="reads /proc")
def test_a_leftover_copy_is_stopped(tmp_path):
    server = server_in(tmp_path)
    try:
        time.sleep(0.2)
        write_running(tmp_path, started_by=999999999, pid=server.pid)  # its own program is gone
        ClusterCopy("bin", str(tmp_path))._stop_leftover()
        assert server.wait(timeout=5) == -9
    finally:
        server.kill()


@pytest.mark.skipif(sys.platform != "linux", reason="reads /proc")
def test_a_copy_that_another_running_program_uses_is_left_alone(tmp_path):
    server = server_in(tmp_path)
    try:
        time.sleep(0.2)
        write_running(tmp_path, started_by=os.getpid(), pid=server.pid)
        with pytest.raises(CopyError, match="another M3"):
            ClusterCopy("bin", str(tmp_path))._stop_leftover()
        assert server.poll() is None
    finally:
        server.kill()


# The real copy (Linux, with the binaries; skipped otherwise)

COPY_BIN = os.environ.get("ARGUS_M3_COPY_BIN", "")


@pytest.mark.skipif(sys.platform != "linux" or COPY_BIN == "", reason="needs Linux and ARGUS_M3_COPY_BIN")
def test_a_real_copy_starts_loads_and_stops(tmp_path):
    the_copy = ClusterCopy(COPY_BIN, str(tmp_path / "copy"))
    the_copy.start()
    try:
        namespace = {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "hr"}}
        account = {
            "apiVersion": "v1",
            "kind": "ServiceAccount",
            "metadata": {"name": "default", "namespace": "hr"},
        }
        config = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": "c", "namespace": "hr"},
            "data": {"k": "v"},
        }
        assert the_copy.load([config, account, namespace]) == []
        assert "ConfigMap hr/c" in the_copy.state()
    finally:
        the_copy.stop()


def real_job(name, status, suspend=False):
    """A Job as a real cluster returns it: its uid is in its labels and its selector."""
    uid_label = "batch.kubernetes.io/controller-uid"
    labels = {uid_label: "real-uid", "controller-uid": "real-uid", "job-name": name}
    labels["batch.kubernetes.io/job-name"] = name
    containers = [{"name": "c", "image": "example.invalid/c:1"}]
    template = {"metadata": {"labels": labels}, "spec": {"restartPolicy": "Never", "containers": containers}}
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": name, "namespace": "hr", "uid": "real-uid", "labels": labels},
        "spec": {
            "suspend": suspend,
            "selector": {"matchLabels": {uid_label: "real-uid"}},
            "template": template,
        },
        "status": status,
    }


@pytest.mark.skipif(sys.platform != "linux" or COPY_BIN == "", reason="needs Linux and ARGUS_M3_COPY_BIN")
def test_a_real_copy_takes_jobs_as_the_real_cluster_made_them(tmp_path):
    started = "2026-12-26T10:00:00Z"
    ended = "2026-12-26T10:01:00Z"
    conditions = []
    for name in ["SuccessCriteriaMet", "Complete"]:
        conditions.append(
            {"type": name, "status": "True", "lastProbeTime": ended, "lastTransitionTime": ended}
        )
    jobs = [
        real_job("running", {"active": 1, "startTime": started, "uncountedTerminatedPods": {}}),
        real_job(
            "finished",
            {
                "succeeded": 1,
                "startTime": started,
                "completionTime": ended,
                "conditions": conditions,
                "uncountedTerminatedPods": {},
            },
        ),
        real_job("suspended", {}, suspend=True),
    ]
    namespace = {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "hr"}}
    the_copy = ClusterCopy(COPY_BIN, str(tmp_path / "copy"))
    the_copy.start()
    try:
        assert the_copy.load([namespace] + jobs) == []
        state = the_copy.state()
    finally:
        the_copy.stop()
    assert the_copy.incomplete_kinds == set()
    for job in jobs:
        loaded = state[key_of(job)]
        assert loaded["metadata"]["labels"] == job["metadata"]["labels"]
        assert loaded["spec"]["selector"] == job["spec"]["selector"]
        assert loaded["spec"]["template"]["metadata"]["labels"] == job["metadata"]["labels"]
        assert loaded["status"] == job["status"]


@pytest.mark.skipif(sys.platform != "linux" or COPY_BIN == "", reason="needs Linux and ARGUS_M3_COPY_BIN")
def test_a_real_copy_takes_pods_that_are_older_than_the_namespaces_limits(tmp_path):
    """Two pods run in a namespace, and later it gets a quota and default sizes. The first pod has no
    memory size; the second has one, and is already in the quota's "used" number."""

    def limited(kind, name, **fields):
        meta = {"name": name, "namespace": "hr"}
        return {"apiVersion": "v1", "kind": kind, "metadata": meta, **fields}

    memory = {"memory": "600Mi"}
    no_size = limited("Pod", "no-size", spec={"containers": [{"name": "c", "image": "c:1"}]})
    with_size = limited("Pod", "with-size", spec={"containers": [{"name": "c", "image": "c:1"}]})
    with_size["spec"]["containers"][0]["resources"] = {"requests": memory}
    quota = limited("ResourceQuota", "q", spec={"hard": {"memory": "1Gi"}})
    quota["status"] = {"hard": {"memory": "1Gi"}, "used": memory}
    sizes = {"type": "Container", "default": {"memory": "300Mi"}, "defaultRequest": {"memory": "300Mi"}}
    limit_range = limited("LimitRange", "l", spec={"limits": [sizes]})
    namespace = {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "hr"}}

    the_copy = ClusterCopy(COPY_BIN, str(tmp_path / "copy"), namespace="hr")
    the_copy.start()
    try:
        assert the_copy.load([namespace, limited("ServiceAccount", "default")]) == []
        pods = []
        for new_pod in [no_size, with_size]:  # created once, so they have every default, as real pods do
            assert the_copy.create(new_pod)[0] == 201
            pods.append(the_copy.state()[key_of(new_pod)])
            the_copy.delete(new_pod)
        assert the_copy.load([quota, limit_range] + pods) == []
        state = the_copy.state()
        new = the_copy.kubectl(["run", "big", "--image=c:1", "--dry-run=server"])
        for loaded in pods:
            assert state[key_of(loaded)]["spec"] == loaded["spec"]
        assert state["ResourceQuota hr/q"]["status"]["used"] == memory
        # The quota still counts for a new pod: 600Mi used + 300Mi (the default size) fit in 1Gi.
        assert new.returncode == 0, new.stderr
        the_copy.replace(
            {**quota, "status": {"hard": {"memory": "1Gi"}, "used": {"memory": "1Gi"}}}, "/status"
        )
        refused = the_copy.kubectl(["run", "big", "--image=c:1", "--dry-run=server"])
        assert "exceeded quota" in refused.stderr
    finally:
        the_copy.stop()
