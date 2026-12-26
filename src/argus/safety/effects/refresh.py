"""Bring a running copy up to date with a new snapshot of the cluster, instead of starting a new copy.

Starting a copy and loading ~600 objects takes seconds; between two commands only a few objects
change. So only those are deleted, changed or created on the copy.

Then the copy's whole state is read and checked: the objects just written must match the snapshot,
and all others must be as they were. If anything differs, or any step fails, CopyError is raised and
the caller starts a new copy. So a failed update costs time; it never changes a verdict.
"""

from argus.safety.effects.cluster_copy import (
    FIRST_KINDS,
    KEPT_AS_ON_COPY,
    CopyError,
    clean,
    keep_job_labels,
    key_of,
    owner_keys,
    served_by_a_pod,
)
from argus.safety.effects.effects import changes_between


def refresh(copy, old, new, state):
    """Change `copy` from the snapshot it holds (`old`) to `new`. Returns the copy's new state.

    `state` is the copy's whole state now (copy.state()). Raises CopyError if the copy can't be
    brought up to date.
    """
    for part in ["read", "unread"]:
        if old.get(part) != new.get(part):
            raise CopyError("the two snapshots don't hold the same resource types")
    for obj in new["objects"]:
        if served_by_a_pod(obj):
            copy.incomplete_kinds.add(obj["kind"])  # the copy doesn't hold these, as in load()
    before = loaded_objects(old)
    after = loaded_objects(new)

    to_delete = []
    for key in before:
        if key not in after or made_again(before[key], after[key]):
            to_delete.append(key)
    to_write = []
    for key in after:
        if key not in before or key in to_delete or changes_between(before[key], after[key]):
            to_write.append(after[key])

    for key in to_delete + [key_of(obj) for obj in to_write]:
        if key.split(" ")[0] in FIRST_KINDS:
            raise CopyError(key + " changed: other objects depend on it, so a new copy is needed")

    uids = {}
    for key in state:
        uids[key] = state[key]["metadata"]["uid"]
    for key in to_delete:
        if key not in state:
            raise CopyError(key + " is not on the copy")
        copy.delete(state[key])
        del uids[key]
    errors = copy.create_in_rounds(to_write, uids)
    if errors:
        raise CopyError("could not update the copy: " + errors[0])

    written = {}
    for obj in to_write:
        written[key_of(obj)] = obj
    now = copy.state()
    problem = first_problem(state, now, written, to_delete)
    if problem != "":
        raise CopyError("the copy is wrong after the update: " + problem)
    return now


def loaded_objects(snapshot):
    """The snapshot's objects that ClusterCopy.load puts on the copy, by key."""
    objects = {}
    for obj in snapshot["objects"]:
        if not served_by_a_pod(obj) and key_of(obj) not in KEPT_AS_ON_COPY:
            objects[key_of(obj)] = obj
    return objects


def made_again(before, after):
    """The object must be deleted and created again: the real cluster did that too (its uid is new),
    or it is a pod whose spec changed, which the API server doesn't accept as an edit."""
    if before["metadata"].get("uid") != after["metadata"].get("uid"):
        return True
    return before["kind"] == "Pod" and before.get("spec") != after.get("spec")


def first_problem(before, now, written, deleted):
    """What is wrong on the copy after an update, as text, or "" if nothing is.

    before, now: the copy's whole state before and after. written: the snapshot objects that were
    created or replaced, by key. deleted: the keys that were deleted (some are also in written).
    """
    for key in sorted(set(before) | set(now) | set(written)):
        if key in deleted and key not in written:
            if key in now:
                return key + " is still there"
            continue
        if key not in now:
            return key + " is missing"
        if key in written:
            changes = changes_between(comparable(written[key]), comparable(now[key]))
        elif key in before:
            changes = changes_between(before[key], now[key])
        else:
            return key + " should not be there"
        if changes:
            return key + " differs in " + changes[0]["field"]
        # The copy gives every object its own uid, and kubectl follows it from an owner to what it
        # owns, so each owner reference must hold the uid of the owner that is on the copy now.
        refs = now[key]["metadata"].get("ownerReferences", [])
        candidates_per_ref = owner_keys(now[key])
        for index in range(len(refs)):
            for owner in candidates_per_ref[index]:
                if owner in now and refs[index]["uid"] != now[owner]["metadata"]["uid"]:
                    return key + " points at an old " + owner
    return ""


def comparable(obj):
    """An object without what the copy sets by itself (ids, versions, times). The status stays."""
    result = clean(obj)
    keep_job_labels(result)  # as on the copy
    if "status" in obj:
        result["status"] = obj["status"]
    for ref in result["metadata"].get("ownerReferences", []):
        ref["uid"] = ""
    return result
