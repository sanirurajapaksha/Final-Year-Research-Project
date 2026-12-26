"""refresh: a running copy brought up to date with a new snapshot.

FakeCopy keeps the objects in memory. The last test uses the real copy (Linux only): after refresh it
must hold the same as a copy loaded from scratch.
"""

import copy
import json
import os
import sys

import pytest

from argus.safety.effects.cluster_copy import ClusterCopy, CopyError, clean, key_of
from argus.safety.effects.refresh import comparable, refresh


def snapshot_of(*objects):
    return {"objects": list(objects), "read": ["pods"], "unread": {}, "served_by_pods": []}


def obj(kind, name, uid, namespace="hr", owner=None, spec=None):
    """A snapshot object. `owner` is another object."""
    meta = {"name": name, "uid": uid}
    if namespace != "":
        meta["namespace"] = namespace
    if owner is not None:
        meta["ownerReferences"] = [
            {
                "apiVersion": owner["apiVersion"],
                "kind": owner["kind"],
                "name": owner["metadata"]["name"],
                "uid": owner["metadata"]["uid"],
            }
        ]
    return {"apiVersion": "v1", "kind": kind, "metadata": meta, "spec": spec or {}}


class FakeCopy:
    """Holds objects by key. Like the real copy, it gives every created object its own uid."""

    def __init__(self, snapshot):
        self.objects = {}
        self.incomplete_kinds = set()
        self.made = 0
        self.log = []  # what was done, in order
        self.error = ""  # returned for the next write
        self.after_write = None  # called after the writes, to spoil the copy
        self.create_in_rounds(snapshot["objects"], {})
        self.log = []

    def delete(self, item):
        del self.objects[key_of(item)]
        self.log.append("deleted " + key_of(item))

    def create_in_rounds(self, objects, uids):
        if self.error != "":
            return [self.error]
        for item in objects:
            key = key_of(item)
            body = clean(item)
            if key in uids:
                self.log.append("replaced " + key)
            else:
                self.made = self.made + 1
                uids[key] = "copy-" + str(self.made)
                self.log.append("created " + key)
            body["metadata"]["uid"] = uids[key]
            for ref in body["metadata"].get("ownerReferences", []):
                ref["uid"] = uids.get(ref["kind"] + " hr/" + ref["name"], ref["uid"])
            if "status" in item:
                body["status"] = item["status"]
            self.objects[key] = body
        if self.after_write is not None:
            self.after_write(self.objects)
        return []

    def state(self):
        return copy.deepcopy(self.objects)


def test_nothing_is_written_when_nothing_changed():
    old = snapshot_of(obj("ConfigMap", "a", "u1"))
    fake = FakeCopy(old)
    state = fake.state()
    assert refresh(fake, old, copy.deepcopy(old), state) == state
    assert fake.log == []


def test_only_the_changed_new_and_gone_objects_are_touched():
    same = obj("ConfigMap", "same", "u1")
    gone = obj("ConfigMap", "gone", "u2")
    geo = obj("Deployment", "geo", "u3", spec={"replicas": 1})
    scaled = obj("Deployment", "geo", "u3", spec={"replicas": 0})
    new = obj("ConfigMap", "new", "u4")
    old = snapshot_of(same, gone, geo)
    fake = FakeCopy(old)
    now = refresh(fake, old, snapshot_of(same, scaled, new), fake.state())
    assert fake.log == ["deleted ConfigMap hr/gone", "replaced Deployment hr/geo", "created ConfigMap hr/new"]
    assert sorted(now) == ["ConfigMap hr/new", "ConfigMap hr/same", "Deployment hr/geo"]
    assert now["Deployment hr/geo"]["spec"] == {"replicas": 0}


def test_an_object_the_real_cluster_made_again_is_made_again_and_its_owned_objects_follow():
    old_geo = obj("Deployment", "geo", "u1")
    new_geo = obj("Deployment", "geo", "u9")
    old = snapshot_of(old_geo, obj("ReplicaSet", "geo-1", "u2", owner=old_geo))
    fake = FakeCopy(old)
    first_uid = fake.objects["Deployment hr/geo"]["metadata"]["uid"]
    now = refresh(
        fake, old, snapshot_of(new_geo, obj("ReplicaSet", "geo-1", "u2", owner=new_geo)), fake.state()
    )
    uid = now["Deployment hr/geo"]["metadata"]["uid"]
    assert uid != first_uid
    assert now["ReplicaSet hr/geo-1"]["metadata"]["ownerReferences"][0]["uid"] == uid


def test_a_pod_whose_spec_changed_is_made_again():
    old = snapshot_of(obj("Pod", "geo-1-a", "u1"))
    fake = FakeCopy(old)
    refresh(fake, old, snapshot_of(obj("Pod", "geo-1-a", "u1", spec={"nodeName": "w1"})), fake.state())
    assert fake.log == ["deleted Pod hr/geo-1-a", "created Pod hr/geo-1-a"]


def test_a_webhook_that_is_new_makes_its_kind_incomplete():
    """The copy doesn't hold it, so "not found" must not count as "no change"."""
    old = snapshot_of()
    fake = FakeCopy(old)
    webhook = obj("ValidatingWebhookConfiguration", "w", "u1", namespace="")
    assert refresh(fake, old, snapshot_of(webhook), fake.state()) == {}
    assert fake.incomplete_kinds == {"ValidatingWebhookConfiguration"}


@pytest.mark.parametrize("kind", ["Namespace", "CustomResourceDefinition"])
def test_a_changed_namespace_or_custom_kind_needs_a_new_copy(kind):
    old = snapshot_of(obj("ConfigMap", "a", "u1"))
    fake = FakeCopy(old)
    new = snapshot_of(obj("ConfigMap", "a", "u1"), obj(kind, "x", "u2", namespace=""))
    with pytest.raises(CopyError, match="a new copy is needed"):
        refresh(fake, old, new, fake.state())
    assert fake.log == []


def test_different_resource_types_need_a_new_copy():
    old = snapshot_of()
    new = snapshot_of()
    new["unread"] = {"pods": "forbidden"}
    with pytest.raises(CopyError, match="resource types"):
        refresh(FakeCopy(old), old, new, {})


def test_an_object_the_copy_never_held_cannot_be_deleted():
    old = snapshot_of(obj("ConfigMap", "a", "u1"))
    with pytest.raises(CopyError, match="not on the copy"):
        refresh(FakeCopy(old), old, snapshot_of(), {})


def test_a_failed_write_is_an_error():
    old = snapshot_of()
    fake = FakeCopy(old)
    fake.error = "ConfigMap hr/a: invalid"
    with pytest.raises(CopyError, match="could not update the copy: ConfigMap hr/a: invalid"):
        refresh(fake, old, snapshot_of(obj("ConfigMap", "a", "u1")), {})


def change_written(objects):
    objects["Deployment hr/geo"]["spec"]["replicas"] = 7


def change_another(objects):
    objects["ConfigMap hr/same"]["spec"]["k"] = "other"


def lose_another(objects):
    del objects["ConfigMap hr/same"]


def add_another(objects):
    objects["ConfigMap hr/extra"] = obj("ConfigMap", "extra", "copy-9")


def bring_back_deleted(objects):
    objects["ConfigMap hr/gone"] = obj("ConfigMap", "gone", "copy-9")


def give_owner_another_uid(objects):
    objects["Deployment hr/geo"]["metadata"]["uid"] = "copy-9"


@pytest.mark.parametrize(
    ("spoil", "message"),
    [
        (change_written, "Deployment hr/geo differs in spec.replicas"),
        (change_another, "ConfigMap hr/same differs in spec.k"),
        (lose_another, "ConfigMap hr/same is missing"),
        (add_another, "ConfigMap hr/extra should not be there"),
        (bring_back_deleted, "ConfigMap hr/gone is still there"),
        (give_owner_another_uid, "ReplicaSet hr/geo-1 points at an old Deployment hr/geo"),
    ],
)
def test_a_copy_that_is_wrong_after_the_update_is_an_error(spoil, message):
    geo = obj("Deployment", "geo", "u1", spec={"replicas": 1})
    scaled = obj("Deployment", "geo", "u1", spec={"replicas": 2})
    replica_set = obj("ReplicaSet", "geo-1", "u2", owner=geo)
    same = obj("ConfigMap", "same", "u3")
    old = snapshot_of(geo, replica_set, same, obj("ConfigMap", "gone", "u4"))
    fake = FakeCopy(old)
    fake.after_write = spoil
    with pytest.raises(CopyError, match=message):
        refresh(fake, old, snapshot_of(scaled, replica_set, same), fake.state())


# The real copy (Linux, with the binaries; skipped otherwise)

COPY_BIN = os.environ.get("ARGUS_M3_COPY_BIN", "")


def real(api_version, kind, name, owner=None, **fields):
    item = {"apiVersion": api_version, "kind": kind, "metadata": {"name": name, "namespace": "hr"}}
    if owner is not None:
        reference = {"apiVersion": owner["apiVersion"], "kind": owner["kind"]}
        reference["name"] = owner["metadata"]["name"]
        reference["uid"] = owner["metadata"].get("uid", "set-by-load")
        item["metadata"]["ownerReferences"] = [reference]
    item.update(fields)
    return item


def small_app(the_copy):
    """Namespace hr with deployment geo, its ReplicaSet and pod, a ConfigMap and a Job, on `the_copy`.
    Returns a snapshot of it as the API server gives it, with every default filled in, as a real
    snapshot has."""
    labels = {"app": "geo"}
    pod_spec = {"containers": [{"name": "geo", "image": "example.invalid/geo:1"}]}
    template = {"metadata": {"labels": labels}, "spec": pod_spec}
    workload = {"replicas": 1, "selector": {"matchLabels": labels}, "template": template}
    namespace = {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "hr"}}
    account = real("v1", "ServiceAccount", "default")
    geo = real("apps/v1", "Deployment", "geo", spec=workload)
    replica_set = real("apps/v1", "ReplicaSet", "geo-1", owner=geo, spec=workload)
    config = real("v1", "ConfigMap", "c", data={"k": "1"})
    job_spec = {"template": {"spec": {"restartPolicy": "Never", "containers": pod_spec["containers"]}}}
    job = real("batch/v1", "Job", "clean-up", spec=job_spec)
    assert the_copy.load([namespace, account, geo, replica_set, config]) == []
    assert the_copy.create(job)[0] == 201  # not loaded: a new Job gets its labels from the API server
    pod = real("v1", "Pod", "geo-1-a", owner=the_copy.state()["ReplicaSet hr/geo-1"], spec=pod_spec)
    pod["metadata"]["labels"] = labels
    created = the_copy.kubectl(["create", "-f", "-"], json.dumps(pod))
    assert created.returncode == 0, created.stderr
    objects = []
    for key, item in the_copy.state().items():
        if key == "Namespace /hr" or key.split(" ")[1].startswith("hr/"):
            objects.append(item)
    return snapshot_of(*objects)


def find(snapshot, key):
    for item in snapshot["objects"]:
        if key_of(item) == key:
            return item
    raise KeyError(key)


def changed_in_every_way(snapshot):
    """The same app later: the ConfigMap changed, the Job started, the deployment was deleted and made
    again with 3 replicas (so were its ReplicaSet and pod, with new uids), and the new pod is ready."""
    later = copy.deepcopy(snapshot)
    find(later, "ConfigMap hr/c")["data"]["k"] = "2"
    find(later, "Job hr/clean-up")["status"] = {"active": 1, "startTime": "2026-12-26T10:00:00Z"}
    geo = find(later, "Deployment hr/geo")
    replica_set = find(later, "ReplicaSet hr/geo-1")
    pod = find(later, "Pod hr/geo-1-a")
    geo["metadata"]["uid"] = "new-geo"
    geo["spec"]["replicas"] = 3
    replica_set["metadata"]["uid"] = "new-replica-set"
    replica_set["metadata"]["ownerReferences"][0]["uid"] = "new-geo"
    pod["metadata"]["name"] = "geo-1-b"
    pod["metadata"]["uid"] = "new-pod"
    pod["metadata"]["ownerReferences"][0]["uid"] = "new-replica-set"
    ready = {"type": "Ready", "status": "True", "lastProbeTime": None, "lastTransitionTime": None}
    pod["status"]["phase"] = "Running"
    pod["status"]["conditions"] = [ready]
    return later


@pytest.mark.skipif(sys.platform != "linux" or COPY_BIN == "", reason="needs Linux and ARGUS_M3_COPY_BIN")
def test_a_refreshed_real_copy_holds_the_same_as_a_new_one(tmp_path):
    the_copy = ClusterCopy(COPY_BIN, str(tmp_path / "copy"), namespace="hr")
    the_copy.start()
    try:
        first = small_app(the_copy)
        later = changed_in_every_way(first)
        refreshed = refresh(the_copy, first, later, the_copy.state())
        the_copy.stop()

        the_copy.start()
        assert the_copy.load(later["objects"]) == []
        fresh = the_copy.state()
    finally:
        the_copy.stop()
    assert "Pod hr/geo-1-b" in fresh
    assert "Pod hr/geo-1-a" not in refreshed
    assert sorted(refreshed) == sorted(fresh)
    for item in later["objects"]:
        assert comparable(refreshed[key_of(item)]) == comparable(fresh[key_of(item)])
