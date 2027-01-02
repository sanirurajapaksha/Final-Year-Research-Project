"""A throwaway copy of the cluster, used to compute a command's effect (plan step 3a).

The copy is a Kubernetes API server and etcd listening on 127.0.0.1 only, with no controllers,
scheduler or kubelet, so nothing runs on it and nothing changes by itself. It is loaded from a
read-only snapshot of the real cluster. Commands then run against the copy, never against the real
cluster: kubectl gets a kubeconfig that names only the copy, and connection flags are refused.

Linux only (tested in WSL): kube-apiserver is published for Linux. Standard library only.
Tested with kube-apiserver v1.32.5, etcd v3.5.16 and kubectl v1.32.5
(experiments/2026-12-16_m3_throwaway-apiserver-dryrun).
"""

import copy
import http.client
import json
import os
import secrets
import shutil
import signal
import socket
import ssl
import subprocess
import time

# Kinds that change by themselves, or that only the API server writes: never copied or compared.
NOISE = ["events", "events.events.k8s.io", "leases.coordination.k8s.io", "componentstatuses"]

# Fields the real cluster set on an object. The copy sets its own when the object is created.
SERVER_FIELDS = [
    "resourceVersion",
    "uid",
    "creationTimestamp",
    "generation",
    "managedFields",
    "selfLink",
    "deletionTimestamp",
    "deletionGracePeriodSeconds",
]

# kubectl flags that would send a command to another cluster or as another user.
CONNECTION_FLAGS = [
    "--kubeconfig",
    "--context",
    "--cluster",
    "--user",
    "--server",
    "-s",
    "--token",
    "--as",
    "--as-group",
    "--as-uid",
    "--username",
    "--password",
    "--certificate-authority",
    "--client-certificate",
    "--client-key",
    "--insecure-skip-tls-verify",
    "--tls-server-name",
]

# The copy's own API server keeps these pointing at itself, so the snapshot's versions are not loaded.
KEPT_AS_ON_COPY = [
    "Service default/kubernetes",
    "Endpoints default/kubernetes",
    "EndpointSlice default/kubernetes",
]

# Loaded before everything else: other objects live in a namespace or are of a custom kind.
FIRST_KINDS = ["Namespace", "CustomResourceDefinition"]

# Loaded after everything else: they refuse or change new pods, and the snapshot's pods already exist.
# (A quota loaded before the pods also counts them twice: its "used" number already includes them.)
LAST_KINDS = ["ResourceQuota", "LimitRange"]

# Secrets are read as namespace, name, type and service-account name only; their data is never read.
SECRET_FIELDS = (
    r'{range .items[*]}{.metadata.namespace}{"\t"}{.metadata.name}{"\t"}{.type}{"\t"}'
    r'{.metadata.annotations.kubernetes\.io/service-account\.name}{"\n"}{end}'
)

# The copy's two admin users. Commands run as m3-copy. M3's own writes (loading the copy, putting it
# back) go as LOADER, so the user's rules can leave them alone (user_rules.py).
# The tokens are new for each program, so a copy that another program started refuses our requests.
TOKEN = secrets.token_hex(16)
LOADER = "m3-loader"
LOADER_TOKEN = secrets.token_hex(16)

# kube-apiserver closes a connection that was idle for a while, so an older one is not used again.
IDLE_LIMIT_S = 30


class CopyError(Exception):
    """The copy could not start, load or answer. M3 then blocks the command (fail-closed)."""


def key_of(obj):
    """An object's key, such as 'Deployment hotel-reservation/geo' or 'Node /kind-worker'."""
    meta = obj["metadata"]
    return obj["kind"] + " " + meta.get("namespace", "") + "/" + meta["name"]


def clean(obj):
    """A copy of `obj` without the fields the real cluster set (ids, versions, status)."""
    result = copy.deepcopy(obj)
    meta = result.get("metadata", {})
    for field in SERVER_FIELDS:
        meta.pop(field, None)
    result.pop("status", None)
    return result


def keep_job_labels(body):
    """Let the copy take a Job as the real cluster made it. Changes `body`.

    A Job's pods carry labels with the Job's uid, written by the API server. The copy gives the Job a
    new uid, so it would refuse the old labels. `manualSelector` tells it to accept them as they are.
    """
    if body["kind"] == "Job" and body["apiVersion"] == "batch/v1":
        body["spec"]["manualSelector"] = True


def json_objects(text):
    """Every object in kubectl's -o json output: one object, a List, or several objects in a row."""
    decoder = json.JSONDecoder()
    objects = []
    text = text.strip()
    position = 0
    while position < len(text):
        obj, position = decoder.raw_decode(text, position)
        if obj.get("kind") == "List":
            objects.extend(obj.get("items", []))
        else:
            objects.append(obj)
        while position < len(text) and text[position].isspace():
            position += 1
    return objects


def owner_keys(obj):
    """The possible keys of each owner (an owner is in the same namespace or cluster-wide)."""
    namespace = obj["metadata"].get("namespace", "")
    keys = []
    for ref in obj["metadata"].get("ownerReferences", []):
        keys.append([ref["kind"] + " " + namespace + "/" + ref["name"], ref["kind"] + " /" + ref["name"]])
    return keys


def served_by_a_pod(obj):
    """True for objects whose work is done by a pod: admission webhooks and aggregated APIs.
    The copy runs no pods, so loading them would make it refuse or fail requests."""
    if obj["kind"] in ["ValidatingWebhookConfiguration", "MutatingWebhookConfiguration"]:
        return True
    if obj["kind"] == "APIService" and obj.get("spec", {}).get("service") is not None:
        return True
    return False


def read_snapshot(context, run):
    """Read every object on the real cluster, ready to load into the copy.

    `run(args)` runs kubectl with these arguments against the real cluster and returns
    (exit code, stdout, stderr). Only `api-resources` and `get` are asked for, always with
    `--context`, so nothing is written and no other cluster is reached.

    Returns {"objects": [...], "read": [resource types], "unread": {resource type: error},
    "served_by_pods": [resource types], "taken_at": the time in UTC}.
    Objects are kept as read, status included.
    Resource types of an aggregated API (served by a pod, e.g. metrics) are not read.
    """
    code, out, err = run(["--context", context, "api-resources", "--verbs=list", "-o", "name"])
    if code != 0:
        raise CopyError("could not list the cluster's resource types: " + err.strip()[:300])
    resources = out.split()

    aggregated_groups = []
    code, out, err = run(["--context", context, "get", "apiservices", "-o", "json"])
    if code != 0:
        raise CopyError("could not read the cluster's APIServices: " + err.strip()[:300])
    for item in json.loads(out).get("items", []):
        if served_by_a_pod(item):
            aggregated_groups.append(item["spec"]["group"])

    snapshot = {"objects": [], "read": [], "unread": {}, "served_by_pods": []}
    snapshot["taken_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())  # as Kubernetes writes times
    to_read = []
    for resource in resources:
        if resource in NOISE or resource == "secrets":
            continue
        if _in_groups(resource, aggregated_groups):
            snapshot["served_by_pods"].append(resource)
            continue
        to_read.append(resource)

    # One call for every type; if it fails, one call per type, to find which type fails.
    code, out, err = run(["--context", context, "get", ",".join(to_read), "-A", "-o", "json"])
    if code == 0:
        snapshot["objects"] = json.loads(out).get("items", [])
        snapshot["read"] = to_read
    else:
        for resource in to_read:
            code, out, err = run(["--context", context, "get", resource, "-A", "-o", "json"])
            if code != 0:
                snapshot["unread"][resource] = err.strip()[:300]
                continue
            snapshot["read"].append(resource)
            snapshot["objects"].extend(json.loads(out).get("items", []))

    if "secrets" in resources:
        code, out, err = run(
            ["--context", context, "get", "secrets", "-A", "-o", "jsonpath=" + SECRET_FIELDS]
        )
        if code != 0:
            snapshot["unread"]["secrets"] = err.strip()[:300]
        else:
            snapshot["read"].append("secrets")
            snapshot["objects"].extend(_secrets_from_lines(out))
    return snapshot


def _in_groups(resource, groups):
    """True if a resource name such as 'pods.metrics.k8s.io' belongs to one of these API groups."""
    for group in groups:
        if resource.endswith("." + group):
            return True
    return False


def _secrets_from_lines(text):
    """Secrets without data, from 'namespace<TAB>name<TAB>type<TAB>service account' lines."""
    secrets = []
    for line in text.splitlines():
        fields = line.split("\t")
        if len(fields) < 3:
            continue
        secret = {
            "apiVersion": "v1",
            "kind": "Secret",
            "type": fields[2],
            "metadata": {"namespace": fields[0], "name": fields[1]},
        }
        if len(fields) > 3 and fields[3] != "":
            secret["metadata"]["annotations"] = {"kubernetes.io/service-account.name": fields[3]}
        secrets.append(secret)
    return secrets


def _as_dict(raw):
    """An API answer as a dict: the JSON object, or {"message": text} for a plain-text answer
    (e.g. /readyz answers "ok")."""
    text = raw.decode("utf-8", errors="replace")
    if text.startswith("{"):
        return json.loads(text)
    return {"message": text}


def context_namespace(context, run):
    """The namespace kubectl uses for `context` when a command names none ("default" if unset).

    The copy must use the same one: otherwise `kubectl scale deploy geo` would look for geo in
    another namespace on the copy, be refused as "not found", and pass as "no change".
    `run` is as for read_snapshot; `config view` only reads the local kubeconfig.
    """
    code, out, err = run(["config", "view", "--minify", "--context", context, "-o", "jsonpath={..namespace}"])
    if code != 0:
        raise CopyError("could not read the context's namespace: " + err.strip()[:300])
    if out.strip() == "":
        return "default"
    return out.strip()


def real_kubectl(kubectl_path="kubectl", timeout_s=120):
    """A `run` function for read_snapshot: kubectl on the real cluster, as an argument list."""

    def run(args):
        proc = subprocess.run([kubectl_path] + args, capture_output=True, text=True, timeout=timeout_s)
        return proc.returncode, proc.stdout, proc.stderr

    return run


def runs_from(pid, work_dir):
    """True if process `pid` is an etcd or API server started with this working folder."""
    try:
        with open("/proc/" + str(pid) + "/cmdline", encoding="utf-8") as f:
            return work_dir + "/" in f.read()
    except OSError:
        return False


def parent_of(pid):
    """The process that `pid` belongs to. Linux gives it another one when its own parent ends."""
    try:
        with open("/proc/" + str(pid) + "/status", encoding="utf-8") as f:
            for line in f:
                if line.startswith("PPid:"):
                    return int(line.split()[1])
    except OSError:
        pass
    return 0


class ClusterCopy:
    """One running copy: start it, load a snapshot, run kubectl on it, stop it."""

    def __init__(
        self,
        bin_dir,
        work_dir,
        kubectl_path="kubectl",
        port=26443,
        etcd_port=12379,
        service_range="10.96.0.0/16",
        namespace="default",
    ):
        # service_range must hold the real cluster's Service IPs (10.96.0.0/16 on kind).
        # namespace is the real context's default namespace (context_namespace).
        self.bin_dir = bin_dir
        self.namespace = namespace
        self.work_dir = work_dir
        self.kubectl_path = kubectl_path
        self.server = "https://127.0.0.1:" + str(port)
        self.port = port
        self.etcd_port = etcd_port
        self.etcd_client = "http://127.0.0.1:" + str(etcd_port)
        self.etcd_peer = "http://127.0.0.1:" + str(etcd_port + 1)
        self.service_range = service_range
        self.processes = []
        # "apiVersion Kind" -> (resource name, namespaced), read from the copy's own API list.
        self.api_paths = {}
        # Kinds the copy doesn't hold completely: a search there may miss some.
        self.incomplete_kinds = set()
        # The part of them that M3 couldn't read on the real cluster, so it doesn't know what is there.
        self.unread_kinds = set()
        # True once the user's own rules are on the copy (user_rules.add_user_rules).
        self.user_rules = False
        # The copy serves a certificate it made itself, on 127.0.0.1, to this process only.
        self.tls = ssl.create_default_context()
        self.tls.check_hostname = False
        self.tls.verify_mode = ssl.CERT_NONE
        # One connection, kept open: a new TLS connection per request is slow.
        self.connection = None
        self.last_used = 0.0

    def kubectl(self, args, stdin_text=None, timeout_s=60):
        """Run kubectl on the copy only. Returns the finished process."""
        for arg in args:
            if arg == "--":
                break
            for flag in CONNECTION_FLAGS:
                if arg == flag or arg.startswith(flag + "="):
                    raise CopyError("refused: " + flag + " would leave the copy")
            if arg.startswith("-s") and not arg.startswith("--"):
                raise CopyError("refused: -s would leave the copy")
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": self.work_dir + "/home",
            "KUBECONFIG": self.work_dir + "/kubeconfig",
        }
        return subprocess.run(
            [self.kubectl_path] + args,
            input=stdin_text,
            capture_output=True,
            text=True,
            env=env,
            timeout=timeout_s,
        )

    def api(self, method, path, body=None, token=LOADER_TOKEN):
        """One request to the copy's own API. Returns (HTTP status, answer as a dict).
        Much faster than one kubectl process per object (the first loader took 293 s that way)."""
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
        headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
        if self.connection is not None and time.monotonic() - self.last_used > IDLE_LIMIT_S:
            self.connection.close()
            self.connection = None
        self.last_used = time.monotonic()
        if self.connection is None:
            self.connection = http.client.HTTPSConnection(
                "127.0.0.1", self.port, context=self.tls, timeout=30
            )
        try:
            self.connection.request(method, path, body=data, headers=headers)
            response = self.connection.getresponse()
            return response.status, _as_dict(response.read())
        except (http.client.HTTPException, OSError):
            self.connection.close()
            self.connection = None
            raise

    def start(self):
        """Start etcd and the API server and wait until the API server is ready.

        Returns the milliseconds it took. Raises CopyError if it doesn't become ready.
        """
        for name in ["etcd", "kube-apiserver"]:
            if not os.path.exists(os.path.join(self.bin_dir, name)):
                raise CopyError(name + " not found in " + self.bin_dir)
        started = time.perf_counter()
        self._stop_leftover()
        self._check_ports_are_free()
        shutil.rmtree(self.work_dir, ignore_errors=True)
        os.makedirs(self.work_dir + "/home")
        os.makedirs(self.work_dir + "/certs")
        self._write_keys_and_kubeconfig()

        etcd_log = open(self.work_dir + "/etcd.log", "w")
        self.processes.append(
            subprocess.Popen(
                [
                    os.path.join(self.bin_dir, "etcd"),
                    "--data-dir",
                    self.work_dir + "/etcd",
                    "--listen-client-urls",
                    self.etcd_client,
                    "--advertise-client-urls",
                    self.etcd_client,
                    "--listen-peer-urls",
                    self.etcd_peer,
                    "--initial-advertise-peer-urls",
                    self.etcd_peer,
                    "--initial-cluster",
                    "default=" + self.etcd_peer,
                    # The copy is thrown away, so etcd need not wait for the disk on every write.
                    "--unsafe-no-fsync",
                ],
                stdout=etcd_log,
                stderr=subprocess.STDOUT,
            )
        )
        api_log = open(self.work_dir + "/apiserver.log", "w")
        self.processes.append(
            subprocess.Popen(
                [
                    os.path.join(self.bin_dir, "kube-apiserver"),
                    "--etcd-servers=" + self.etcd_client,
                    "--bind-address=127.0.0.1",
                    "--advertise-address=127.0.0.1",
                    "--secure-port=" + str(self.port),
                    "--cert-dir=" + self.work_dir + "/certs",
                    "--token-auth-file=" + self.work_dir + "/tokens.csv",
                    "--authorization-mode=RBAC",
                    "--service-account-issuer=https://kubernetes.default.svc.cluster.local",
                    "--service-account-key-file=" + self.work_dir + "/sa.pub",
                    "--service-account-signing-key-file=" + self.work_dir + "/sa.key",
                    "--service-cluster-ip-range=" + self.service_range,
                    "--allow-privileged=true",
                ],
                stdout=api_log,
                stderr=subprocess.STDOUT,
            )
        )
        pids = []
        for process in self.processes:
            pids.append(process.pid)
        with open(self.work_dir + "/running.json", "w", encoding="utf-8") as f:
            json.dump({"started_by": os.getpid(), "servers": pids}, f)

        for _attempt in range(120):
            if not self.alive():
                break
            try:
                status, _answer = self.api("GET", "/readyz")
            except (http.client.HTTPException, OSError):
                status = 0
            if status == 200:
                return round((time.perf_counter() - started) * 1000)
            time.sleep(0.5)
        self.stop()
        raise CopyError("the copy did not start; see the logs in " + self.work_dir)

    def _stop_leftover(self):
        """Stop a copy left running in this folder by a program that was killed: it still holds the
        ports. Raises CopyError if the program that started it is still running."""
        try:
            with open(self.work_dir + "/running.json", encoding="utf-8") as f:
                left = json.load(f)
        except (OSError, ValueError):
            return  # no copy was started here, or the program was killed while writing this file
        for pid in left["servers"]:
            if not runs_from(pid, self.work_dir):
                continue
            if parent_of(pid) == left["started_by"]:
                raise CopyError("another M3 is using the copy in " + self.work_dir)
            os.kill(pid, signal.SIGKILL)
            for _attempt in range(50):
                if not runs_from(pid, self.work_dir):
                    break
                time.sleep(0.1)

    def _check_ports_are_free(self):
        """Raises CopyError if something already listens on the copy's ports. Another copy there could
        answer in place of this one, and M3 would then check commands on the wrong cluster state."""
        for port in [self.port, self.etcd_port, self.etcd_port + 1]:
            with socket.socket() as probe:
                if probe.connect_ex(("127.0.0.1", port)) == 0:
                    raise CopyError("port " + str(port) + " is in use; is another M3 running?")

    def _write_keys_and_kubeconfig(self):
        """The service-account key pair, the copy's two admin tokens, and a kubeconfig for commands."""
        key = self.work_dir + "/sa.key"
        subprocess.run(["openssl", "genrsa", "-out", key, "2048"], check=True, capture_output=True)
        subprocess.run(
            ["openssl", "rsa", "-in", key, "-pubout", "-out", self.work_dir + "/sa.pub"],
            check=True,
            capture_output=True,
        )
        with open(self.work_dir + "/tokens.csv", "w", encoding="utf-8") as f:
            f.write(TOKEN + ',m3-copy,1,"system:masters"\n')
            f.write(LOADER_TOKEN + "," + LOADER + ',2,"system:masters"\n')
        lines = [
            "apiVersion: v1",
            "kind: Config",
            "clusters:",
            "- name: m3-copy",
            "  cluster:",
            "    server: " + self.server,
            "    insecure-skip-tls-verify: true",
            "users:",
            "- name: m3-copy",
            "  user:",
            "    token: " + TOKEN,
            "contexts:",
            "- name: m3-copy",
            "  context:",
            "    cluster: m3-copy",
            "    user: m3-copy",
            "    namespace: " + self.namespace,
            "current-context: m3-copy",
            "",
        ]
        with open(self.work_dir + "/kubeconfig", "w", encoding="utf-8") as f:
            f.write("\n".join(lines))

    def alive(self):
        """True while both server processes are still running (another copy on the port would
        answer /readyz, but our API server would have exited)."""
        for process in self.processes:
            if process.poll() is not None:
                return False
        return len(self.processes) == 2

    def stop(self):
        """Stop the API server, then etcd. They are killed, not asked to finish: the copy's data is
        thrown away, and an API server without etcd takes a long time to end by itself."""
        if self.connection is not None:
            self.connection.close()
            self.connection = None
        for process in reversed(self.processes):
            process.kill()
            process.wait()
        self.processes = []

    def read_api_paths(self):
        """Learn each kind's resource name and scope from the copy's own API list."""
        proc = self.kubectl(["api-resources", "--no-headers"])
        if proc.returncode != 0:
            raise CopyError("could not list the copy's resource types: " + proc.stderr.strip()[:300])
        self.api_paths = {}
        for line in proc.stdout.splitlines():
            fields = line.split()  # NAME [SHORTNAMES] APIVERSION NAMESPACED KIND
            self.api_paths[fields[-3] + " " + fields[-1]] = (fields[0], fields[-2] == "true")

    def object_uri(self, obj, with_name):
        """The API path of an object's collection (for create) or of the object (for replace)."""
        resource, namespaced = self.api_paths[obj["apiVersion"] + " " + obj["kind"]]
        uri = "/apis/" + obj["apiVersion"]
        if obj["apiVersion"] == "v1":
            uri = "/api/v1"
        if namespaced:
            uri = uri + "/namespaces/" + obj["metadata"].get("namespace", "default")
        uri = uri + "/" + resource
        if with_name:
            uri = uri + "/" + obj["metadata"]["name"]
        return uri

    def create(self, body):
        """Create one object exactly as given; if the copy already has it (the API server makes
        some objects itself, e.g. default namespaces and system roles), replace it.
        Returns (HTTP status, answer). Raw API calls keep the object as given: plain
        `kubectl create` and `replace` rewrite the last-applied annotation (found in run 8)."""
        if body["apiVersion"] + " " + body["kind"] not in self.api_paths:
            return 404, {"message": "the copy doesn't serve " + body["apiVersion"] + " " + body["kind"]}
        status, answer = self.api("POST", self.object_uri(body, False), body)
        if status == 409 and answer.get("reason") == "AlreadyExists":
            return self.replace(body, "")
        return status, answer

    def replace(self, body, subresource):
        """Replace one object (or its /status) with `body`, on top of the copy's current version.
        Returns (HTTP status, answer)."""
        uri = self.object_uri(body, True)
        status, current = self.api("GET", uri)
        if status != 200:
            return status, current
        body = copy.deepcopy(body)
        body["metadata"]["resourceVersion"] = current["metadata"]["resourceVersion"]
        return self.api("PUT", uri + subresource, body)

    def delete(self, obj):
        """Delete one object at once. No controller or kubelet runs on the copy to finish a deletion,
        so its finalizers are removed first. No answer is returned: the caller checks the copy's
        state afterwards."""
        uri = self.object_uri(obj, True)
        status, current = self.api("GET", uri)
        if status == 200 and current["metadata"].get("finalizers"):
            del current["metadata"]["finalizers"]
            self.api("PUT", uri, current)
        self.api("DELETE", uri, {"apiVersion": "v1", "kind": "DeleteOptions", "gracePeriodSeconds": 0})

    def load(self, objects):
        """Create every snapshot object on the copy. Returns the errors, one line each.

        - An object waits until its owners exist, then points at their new uids (the copy gives
          every object a new uid; kubectl follows ownerReferences, e.g. rollout undo finds old
          ReplicaSets).
        - An object that fails is tried again in the next round, because it may need another
          object first (e.g. a pod needs its ServiceAccount).
        - Each object's status is written back after it is created: no controller sets it on
          the copy, and some checks read it (e.g. a ResourceQuota without status makes the API
          server refuse new pods).
        - If the API server changes an object while creating it (e.g. it taints every new Node
          "not-ready" until a kubelet reports), the snapshot's version is put back.
        - A Job keeps its real labels (keep_job_labels).
        - Objects served by a pod (webhooks, aggregated APIs) are not copied, and the API
          server's own address objects (KEPT_AS_ON_COPY) are left as the copy has them.
        - Kinds with an error or a skipped object are marked incomplete.
        """
        self.read_api_paths()
        first = []
        rest = []
        last = []
        errors = []
        for obj in objects:
            if served_by_a_pod(obj):
                errors.append(key_of(obj) + ": not copied, it is served by a pod")
                self.incomplete_kinds.add(obj["kind"])
            elif key_of(obj) in KEPT_AS_ON_COPY:
                continue
            elif obj["kind"] in FIRST_KINDS:
                first.append(obj)
            elif obj["kind"] in LAST_KINDS:
                last.append(obj)
            else:
                rest.append(obj)
        new_uids = {}
        errors.extend(self.create_in_rounds(first, new_uids))
        for obj in first:
            if obj["kind"] == "CustomResourceDefinition":
                # A new CustomResourceDefinition adds its kind once the API server has set it up.
                self.kubectl(["wait", "--for=condition=Established", "crd", "--all", "--timeout=30s"])
                self.read_api_paths()
                break
        errors.extend(self.create_in_rounds(rest, new_uids))
        errors.extend(self.create_in_rounds(last, new_uids))
        return errors

    def create_in_rounds(self, objects, new_uids):
        """Create what can be created; try the rest again until a round creates nothing.
        An object already in `new_uids` (key -> uid on the copy) is replaced. Returns the errors."""
        snapshot_keys = set()
        for obj in objects:
            snapshot_keys.add(key_of(obj))
        last_error = {}
        pending = objects
        while len(pending) > 0:
            waiting = []
            for obj in pending:
                if self._waits_for_owner(obj, snapshot_keys, new_uids):
                    waiting.append(obj)
                    continue
                error = self.create_one(obj, new_uids)
                if error != "":
                    last_error[key_of(obj)] = error
                    waiting.append(obj)
            if len(waiting) == len(pending):
                break
            pending = waiting
        errors = []
        for obj in pending:
            errors.append(key_of(obj) + ": " + last_error.get(key_of(obj), "its owner could not be created"))
            self.incomplete_kinds.add(obj["kind"])
        return errors

    def _waits_for_owner(self, obj, snapshot_keys, new_uids):
        """True if an owner of `obj` is in the snapshot but not yet created on the copy."""
        for candidates in owner_keys(obj):
            for owner in candidates:
                if owner in snapshot_keys and owner not in new_uids:
                    return True
        return False

    def create_one(self, obj, new_uids):
        """Create one object (or replace it, if it is in new_uids), then write its status.
        Returns "" or the error.
        Also used to put an object back after a command ran on the copy (new_uids is then {})."""
        body = clean(obj)
        keep_job_labels(body)
        refs = body["metadata"].get("ownerReferences", [])
        candidates_per_ref = owner_keys(body)
        for index in range(len(refs)):
            for owner in candidates_per_ref[index]:
                if owner in new_uids:
                    refs[index]["uid"] = new_uids[owner]
        if key_of(body) in new_uids:
            status, answer = self.replace(body, "")
        else:
            status, answer = self.create(body)
        if status >= 300:
            return answer.get("message", "HTTP " + str(status))[:300]
        new_uids[key_of(answer)] = answer["metadata"]["uid"]
        uri = self.object_uri(answer, True)
        if json.dumps(answer.get("spec"), sort_keys=True) != json.dumps(body.get("spec"), sort_keys=True):
            put_back = copy.deepcopy(body)
            put_back["metadata"]["resourceVersion"] = answer["metadata"]["resourceVersion"]
            status, answer = self.api("PUT", uri, put_back)
            if status >= 300:
                return "spec: " + answer.get("message", "HTTP " + str(status))[:300]
        if "status" not in obj:
            return ""
        with_status = copy.deepcopy(answer)
        with_status["status"] = obj["status"]
        status, answer = self.api("PUT", uri + "/status", with_status)
        if status == 409:
            # The API server changed the object meanwhile (e.g. a new CustomResourceDefinition).
            status, answer = self.replace(with_status, "/status")
        if status == 404:
            # This kind has no /status path: its status is part of the object itself.
            status, answer = self.replace(with_status, "")
        if status >= 300:
            return "status: " + answer.get("message", "HTTP " + str(status))[:300]
        return ""

    def listable(self):
        """Every resource type the copy can list, minus the noisy ones."""
        proc = self.kubectl(["api-resources", "--verbs=list", "-o", "name"])
        if proc.returncode != 0:
            raise CopyError("could not list the copy's resource types: " + proc.stderr.strip()[:300])
        names = []
        for name in proc.stdout.split():
            if name not in NOISE:
                names.append(name)
        return names

    def state(self):
        """Every object on the copy, by key, in one kubectl call."""
        proc = self.kubectl(["get", ",".join(self.listable()), "-A", "-o", "json"])
        if proc.returncode != 0:
            raise CopyError("could not list the copy's state: " + proc.stderr.strip()[:300])
        objects = {}
        for item in json.loads(proc.stdout)["items"]:
            objects[key_of(item)] = item
        return objects
