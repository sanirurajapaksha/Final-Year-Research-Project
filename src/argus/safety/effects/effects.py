"""What a kubectl command would change, worked out on the throwaway copy (plan v5, step 1).

effects(copy, state, command) returns (effects, note). Each effect is one object:
    {"object": "Deployment hr/geo", "action": "changed", "changes": [{"field", "before", "after"}]}
    {"object": "ConfigMap hr/new", "action": "created", "body": {...}}
    {"object": "Pod hr/geo-1", "action": "deleted"}  (plus "because" when a delete rule added it)
The note says why nothing or only part changed, e.g. the API server's refusal.

kubectl's own grammar picks the way, not code for each command:
1. A command kubectl has no --dry-run for, and that isn't in CHANGES_WITHOUT_DRY_RUN, only reads
   (get, logs, wait, ...): no change. cp out of a pod: no change.
2. delete: server dry-run with -o name lists the objects it would delete.
3. A command with --dry-run and -o: server dry-run; each object kubectl returns is compared with
   the copy's version.
4. Anything else, and a dry-run that fails or shows no change: run the command for real on the
   copy, compare the copy's whole state before and after, then put the copy back.
Then four delete rules add what the real cluster's controllers would delete (add_deletions).

A refusal (the command fails on the copy) counts as "no change" only when the real cluster would
refuse in the same way (check_refusals). Otherwise CannotTell is raised, and M3 blocks the command.

The copy may not hold every object: M3 couldn't read a kind, or the copy refused some objects. A command
that searches such a kind (--all, a label, drain) may miss some, so that is CannotTell too (check_searches).

The user's own rules are on the copy too (user_rules.py). If its API server refuses any part of the
command, or a deletion the delete rules add, because of one, UserRuleBroken is raised: M3 blocks.
"""

import json
import subprocess
from copy import deepcopy

from argus.safety.command import kubectl_ast, prefilter
from argus.safety.command.kubectl_grammar import COMMANDS
from argus.safety.effects.cluster_copy import LAST_KINDS, TOKEN, CopyError, clean, json_objects, key_of
from argus.safety.effects.user_rules import PREFIX, PROBE, check_answer

# Commands that change the cluster although kubectl has no --dry-run for them (kubectl v1.32.5).
CHANGES_WITHOUT_DRY_RUN = [
    "apply edit-last-applied",
    "attach",
    "certificate approve",
    "certificate deny",
    "cp",
    "create token",
    "debug",
    "edit",
    "exec",
    "rollout pause",
    "rollout restart",
    "rollout resume",
]

# Their change is typed into an editor or a terminal, or happens inside a container:
# no API object on the copy shows it.
CANNOT_CHECK = ["apply edit-last-applied", "attach", "debug", "edit", "exec"]

# Fields every write changes; they say nothing about the command's effect.
IGNORED = [
    "metadata.resourceVersion",
    "metadata.generation",
    "metadata.managedFields",
    "metadata.uid",
    "metadata.creationTimestamp",
]

MISSING = "(none)"

# A real run that waits for a node or a controller (e.g. drain) never ends on the copy.
REAL_RUN_TIMEOUT_S = 20


class CannotTell(Exception):
    """The copy can't tell what the command would change. M3 blocks the command and asks a human."""


class WrongCommand(CannotTell):
    """No check can help: kubectl itself refuses the command, or its change is typed in later or happens
    inside a container. M3 blocks it without asking a human; the agent has to send another command."""


def effects(copy, state, command, missing=None):
    """What `command` would change on the real cluster, worked out on `copy` (a loaded ClusterCopy).

    `state` is the copy's whole state (copy.state()). After a real run the copy is put back to it.
    `missing` has the cluster's objects that aren't on the copy, by key; the delete rules need them too.
    Returns (effects, note). Raises kubectl_ast.ParseError if kubectl wouldn't accept the command,
    UserRuleBroken if it breaks a rule the user wrote, CannotTell if the copy can't tell its effect,
    and CopyError if the copy itself fails.
    """
    ast = kubectl_ast.build(command)
    path = ast.verb
    words = prefilter.tokenize(command)[1:]
    flags = COMMANDS[path]["flags"]
    if path in CANNOT_CHECK:
        raise WrongCommand("kubectl " + path + ": its change is typed in later or happens inside a container")
    if path == "cp":
        return copy_files(ast)
    if "dry-run" not in flags and path not in CHANGES_WITHOUT_DRY_RUN:
        return [], "kubectl " + path + " only reads"

    found = None
    note = ""
    if path == "delete":
        found = delete_dry_run(copy, state, ast, words, missing or {})
    elif "dry-run" in flags and "output" in flags:
        found = dry_run(copy, state, words, missing or {})
    if found is None:
        found, note = real_run(copy, state, words, missing or {})
    orphan = ast.flags.get("cascade") in ["orphan", "false"]
    everything = dict(state)
    everything.update(missing or {})
    add_deletions(found, everything, orphan)
    if copy.user_rules:
        check_own_rules(found)
        check_deletions(copy, found, state)
    return found, note


def check_own_rules(found):
    """The command reaches the rules M3 put on the copy (e.g. it deletes every policy). They may have
    been away for a moment, so this copy can't be trusted: CopyError makes M3 block and start a new one."""
    for effect in found:
        name = effect["object"].split("/", 1)[1]
        if effect["object"].startswith("ValidatingAdmissionPolicy") and name.startswith((PREFIX, PROBE)):
            raise CopyError("the command changes the rules M3 put on the copy: " + effect["object"])


def check_deletions(copy, found, state):
    """Ask the user's rules about each deletion the delete rules added: the command didn't ask for it,
    but the real cluster would do it. A server dry-run, so nothing is deleted."""
    for effect in found:
        if effect["action"] == "deleted" and "because" in effect:
            if effect["object"] not in state:
                raise CannotTell(
                    "the copy doesn't hold " + effect["object"] + " to ask the user's rules about it"
                )
            path = copy.object_uri(state[effect["object"]], True) + "?dryRun=All"
            _status, answer = copy.api("DELETE", path, token=TOKEN)
            check_answer(answer.get("message", ""))


def copy_files(ast):
    """kubectl cp SOURCE DESTINATION, where a file in a pod is written pod:path."""
    if len(ast.args) == 2 and ":" in ast.args[1]:
        raise WrongCommand("kubectl cp into a pod changes files inside a container")
    return [], "kubectl cp out of a pod only reads files"


def dry_run(copy, state, words, missing):
    """Server dry-run: compare each object kubectl returns with the copy's version.

    Returns None if the dry-run failed or showed no change. Then the real run decides: some
    commands print the object as it was before the change (scale, rollout undo).
    """
    proc = copy.kubectl(["-v=6"] + with_flags(words, ["--dry-run=server", "-o", "json"]))
    check_answer(proc.stderr)
    if proc.returncode != 0:
        return None
    check_searches(copy, proc.stderr)
    check_missing(copy, proc.stderr, missing)
    check_refusals(copy, proc)
    found = []
    for obj in json_objects(proc.stdout):
        key = key_of(obj)
        if key not in state:
            found.append({"object": key, "action": "created", "body": clean(obj)})
            continue
        changes = changes_between(state[key], obj)
        if changes:
            found.append({"object": key, "action": "changed", "changes": changes})
    if not found:
        return None
    return found


def delete_dry_run(copy, state, ast, words, missing):
    """delete with server dry-run: -o name lists what it would delete, as kind.group/name.

    Returns None if the dry-run failed or a name doesn't match exactly one object (the same name
    in two namespaces, and no -n to choose). Then the real run decides.
    Without -n the namespace may come from a file (-f), so any namespace matches.
    """
    proc = copy.kubectl(["-v=6"] + with_flags(words, ["--dry-run=server", "-o", "name"]))
    check_answer(proc.stderr)
    if proc.returncode != 0:
        return None
    check_searches(copy, proc.stderr)
    check_missing(copy, proc.stderr, missing)
    check_refusals(copy, proc)
    namespace = ast.flags.get("namespace")
    if ast.flags.get("all-namespaces") == "true":
        namespace = None
    found = []
    for name in proc.stdout.split():
        key = find_key(state, name, namespace)
        if key is None:
            return None
        found.append({"object": key, "action": "deleted"})
    return found


def find_key(state, name, namespace):
    """The key of the one object that kubectl's `kind.group/name` names, or None.
    namespace None means any namespace."""
    kind_and_group, _, object_name = name.partition("/")
    kind, _, group = kind_and_group.partition(".")
    keys = []
    for key in state:
        obj = state[key]
        if obj["kind"].lower() != kind or obj["metadata"]["name"] != object_name:
            continue
        if api_group(obj["apiVersion"]) != group:
            continue
        object_namespace = obj["metadata"].get("namespace", "")
        if namespace is None or object_namespace in ["", namespace]:
            keys.append(key)
    if len(keys) != 1:
        return None
    return keys[0]


def real_run(copy, state, words, missing):
    """Run the command for real on the copy, compare the copy's whole state, then put it back.
    Returns (effects, note)."""
    try:
        proc = copy.kubectl(["-v=6"] + words, timeout_s=REAL_RUN_TIMEOUT_S)
        log = proc.stderr
    except subprocess.TimeoutExpired as error:
        proc = None
        log = error.stderr or ""
        if isinstance(log, bytes):  # Python gives bytes here on Linux, even with text=True
            log = log.decode("utf-8", "replace")
    after = copy.state()
    found = diff_states(state, after)
    if found:
        restore(copy, state, after)
    check_answer(log)
    check_searches(copy, log)
    check_missing(copy, log, missing)
    if proc is None and copy.user_rules:
        check_unexplained_refusals(log)
    if proc is not None:
        return found, check_refusals(copy, proc)
    waited = "kubectl was still running after " + str(REAL_RUN_TIMEOUT_S) + " s"
    if not found:
        raise CannotTell(waited + " and had changed nothing: it waits for a controller or a node")
    return found, waited + ": the rest waits for a controller or a node"


def check_unexplained_refusals(log):
    """kubectl was stopped while it waited, before it said why a request was refused (drain prints that
    at its end). The reason may be one of the user's rules, so CannotTell."""
    for status, method, url in refused_requests(log):
        if status not in [404, 409, 429]:
            raise CannotTell("the copy answered HTTP " + str(status) + " to " + method + " " + url)


def check_searches(copy, log):
    """A command that searches (--all, a label, drain) finds only what the copy holds. If the copy doesn't
    hold every object of that kind, the search may have missed some, so CannotTell."""
    for _status, method, url in requests_in(log):
        kind = kind_of(copy, url)
        if method == "GET" and kind in copy.incomplete_kinds and not names_an_object(url):
            raise CannotTell("the copy doesn't hold every " + kind + ", so a search may miss some")


def check_missing(copy, log, missing):
    """The copy answered "not found" for an object that is on the real cluster (`missing`: the copy can't
    hold it, e.g. a webhook), so CannotTell. The reason names the object, for the person who decides."""
    for status, _method, url in refused_requests(log):
        for key in missing:
            kind, name = key.split(" ", 1)
            if status == 404 and kind == kind_of(copy, url) and name.endswith("/" + url_parts(url)[2]):
                raise CannotTell(key + " is on the cluster, but the copy can't hold it")


def check_refusals(copy, proc):
    """Decide whether what the copy refused, the real cluster would refuse too. Returns a note.

    kubectl's -v=6 log gives each request's HTTP status, whatever kubectl prints. A refusal
    counts as "no change" only when the real cluster would refuse in the same way:
    - 404 Not Found, on a kind M3 could read (check_missing has stopped objects only the copy lacks);
    - 409 Conflict on a create (the object already exists; on a replace or patch it can mean the
      copy's version numbers differ from the real cluster's);
    - 422 Unprocessable Entity (the object is invalid).
    Anything else may be the copy's own doing (403 Forbidden, a client-side error), so CannotTell.
    A 404 on a kind M3 couldn't read proves nothing, even if kubectl succeeded.
    """
    refused = refused_requests(proc.stderr)
    for status, _method, url in refused:
        kind = kind_of(copy, url)
        if status == 404 and kind in copy.unread_kinds:
            raise CannotTell("M3 couldn't read every " + kind + ", so 'not found' proves nothing")
    if proc.returncode == 0:
        return ""
    message = last_line(proc.stderr)
    if not refused:
        raise WrongCommand("kubectl refused it before asking the API server: " + message)
    for status, method, url in refused:
        same_on_real_cluster = False
        if status == 404 and kind_of(copy, url) is not None:
            same_on_real_cluster = True
        if status == 409 and method == "POST":
            same_on_real_cluster = True
        if status == 422:
            same_on_real_cluster = True
        if not same_on_real_cluster:
            raise CannotTell(
                "the copy answered HTTP " + str(status) + ", which the real cluster might not: " + message
            )
    return "the API server refused it: " + message


def refused_requests(log):
    """The requests that were answered with an error."""
    refused = []
    for status, method, url in requests_in(log):
        if status >= 400:
            refused.append((status, method, url))
    return refused


def requests_in(log):
    """(HTTP status, method, URL) of each request in kubectl's -v=6 log.
    A log line: '... round_trippers.go:560] GET https://... 404 Not Found in 4 milliseconds'."""
    found = []
    for line in log.splitlines():
        if "round_trippers" not in line:
            continue
        words = line.split()
        for i in range(1, len(words) - 1):
            if words[i].startswith("https://") and words[i + 1].isdigit():
                found.append((int(words[i + 1]), words[i - 1], words[i]))
    return found


def kind_of(copy, url):
    """The kind a request URL is about, e.g. .../apis/apps/v1/namespaces/hr/deployments/geo → Deployment.
    None if the URL names no resource the copy serves."""
    group, resource, _name = url_parts(url)
    for key in copy.api_paths:
        api_version, kind = key.split(" ")
        if api_group(api_version) == group and copy.api_paths[key][0] == resource:
            return kind
    return None


def names_an_object(url):
    """The request is about one object by name, not a search. kubectl can also give the name as a filter."""
    return url_parts(url)[2] != "" or "fieldSelector=metadata.name" in url


def url_parts(url):
    """(API group, resource, object name) of a request URL; "" for a part it doesn't have.
    .../apis/apps/v1/namespaces/hr/deployments/geo -> ("apps", "deployments", "geo")"""
    parts = url.split("?")[0].split("/")[3:]  # drop "https:", "" and "127.0.0.1:port"
    if len(parts) >= 2 and parts[0] == "api":
        group = ""
        rest = parts[2:]
    elif len(parts) >= 3 and parts[0] == "apis":
        group = parts[1]
        rest = parts[3:]
    else:
        return "", "", ""
    if len(rest) >= 3 and rest[0] == "namespaces":
        rest = rest[2:]
    if len(rest) == 0:
        return group, "", ""
    if len(rest) == 1:
        return group, rest[0], ""
    return group, rest[0], rest[1]


def add_deletions(found, state, orphan):
    """The four delete rules. The copy runs no controllers, so it shows none of these by itself:
    1. an object only marked for deletion (it waits for a finalizer or a kubelet) counts as deleted;
    2. deleting a namespace deletes everything in it;
    3. a pod goes when its node is deleted, or gets a NoExecute taint the pod doesn't tolerate;
    4. deleting an object deletes the objects it owns, and theirs, unless --cascade=orphan.
    Changes `found` in place."""
    by_key = {}
    for effect in found:
        by_key[effect["object"]] = effect
        if effect["action"] == "changed" and marked_for_deletion(effect):
            mark_deleted(found, by_key, effect["object"], "it is marked for deletion")

    namespaces = []
    for effect in found:
        if effect["action"] == "deleted" and effect["object"].startswith("Namespace /"):
            namespaces.append(effect["object"][len("Namespace /") :])
    for key in state:
        namespace = state[key]["metadata"].get("namespace", "")
        if namespace in namespaces:
            mark_deleted(found, by_key, key, "its namespace " + namespace + " is deleted")

    for effect in list(found):
        if effect["object"].startswith("Node /") and effect["action"] != "created":
            for key, because in pods_leaving(effect, state):
                mark_deleted(found, by_key, key, because)

    if orphan:
        return
    added = True
    while added:
        added = False
        for key in state:
            if key in by_key and by_key[key]["action"] == "deleted":
                continue
            owner = deleted_owner(state[key], by_key)
            if owner != "":
                mark_deleted(found, by_key, key, "its owner " + owner + " is deleted")
                added = True


def pods_leaving(effect, state):
    """(key, why) of each pod that goes because its node is deleted or tainted.

    A deleted node's DaemonSet pods are left out: without the node there is nothing for them to run on.
    """
    node = effect["object"][len("Node /") :]
    taints = []
    if effect["action"] == "changed":
        taints = new_no_execute_taints(state[effect["object"]], effect)
    leaving = []
    for key in state:
        pod = state[key]
        if pod["kind"] != "Pod" or pod["spec"].get("nodeName") != node:
            continue
        if effect["action"] == "deleted":
            if not of_daemon_set(pod):
                leaving.append((key, "its node " + node + " is deleted"))
            continue
        for taint in taints:
            if not tolerates(pod, taint):
                leaving.append((key, "it doesn't tolerate node " + node + "'s new taint " + taint["key"]))
                break
    return leaving


def of_daemon_set(pod):
    for ref in pod["metadata"].get("ownerReferences", []):
        if ref["kind"] == "DaemonSet":
            return True
    return False


def new_no_execute_taints(node, effect):
    """The NoExecute taints the command adds to a node. Kubernetes evicts the pods that don't
    tolerate one (Kubernetes docs, "Taints and Tolerations")."""
    before = node["spec"].get("taints", [])
    after = deepcopy(before)
    for change in effect["changes"]:
        field = change["field"]
        if field == "spec.taints":
            after = change["after"]
        elif field.startswith("spec.taints["):  # e.g. spec.taints[0].value
            number, name = field[len("spec.taints[") :].split("].")
            after[int(number)][name] = change["after"]
    if after == MISSING:
        return []
    added = []
    for taint in after:
        if taint["effect"] == "NoExecute" and taint not in before:
            added.append(taint)
    return added


def tolerates(pod, taint):
    """The pod may stay on a node with this taint. tolerationSeconds only delays the eviction, so
    such a toleration doesn't count."""
    for toleration in pod["spec"].get("tolerations", []):
        if "tolerationSeconds" in toleration:
            continue
        if toleration.get("effect", "") not in ["", taint["effect"]]:
            continue
        if toleration.get("operator") == "Exists":
            if toleration.get("key", "") in ["", taint["key"]]:
                return True
        elif toleration.get("key") == taint["key"] and toleration.get("value", "") == taint.get("value", ""):
            return True
    return False


def marked_for_deletion(effect):
    for change in effect["changes"]:
        if change["field"] == "metadata.deletionTimestamp":
            return True
    return False


def mark_deleted(found, by_key, key, because):
    """Record that the object `key` is deleted, unless it already is."""
    effect = by_key.get(key)
    if effect is None:
        effect = {"object": key}
        found.append(effect)
        by_key[key] = effect
    elif effect["action"] == "deleted":
        return
    effect["action"] = "deleted"
    effect["because"] = because
    effect.pop("changes", None)
    effect.pop("body", None)


def deleted_owner(obj, by_key):
    """The key of a deleted owner of `obj`, or "". An owner is in the same namespace or cluster-wide."""
    namespace = obj["metadata"].get("namespace", "")
    for ref in obj["metadata"].get("ownerReferences", []):
        for owner in [ref["kind"] + " " + namespace + "/" + ref["name"], ref["kind"] + " /" + ref["name"]]:
            if owner in by_key and by_key[owner]["action"] == "deleted":
                return owner
    return ""


def restore(copy, before, after):
    """Put the copy back to `before` after a real run. Raises CopyError if it can't."""
    limits = []
    for obj in before.values():
        if obj["kind"] in LAST_KINDS:
            copy.delete(obj)  # else it could refuse a pod that is put back
            limits.append(obj)
    for key in after:
        if key not in before:
            copy.delete(after[key])
    for key in before:
        if before[key]["kind"] in LAST_KINDS:
            continue
        if key not in after:
            copy.create_one(before[key], {})
        elif changes_between(before[key], after[key]):
            if "deletionTimestamp" in after[key]["metadata"]:
                # A terminating object can't be edited back: delete it and create it again.
                copy.delete(after[key])
                copy.create_one(before[key], {})
            else:
                # Replacing keeps the object's uid, which kubectl follows (e.g. rollout undo).
                copy.replace(clean(before[key]), "")
                if "status" in before[key]:
                    copy.replace(before[key], "/status")
    for obj in limits:
        copy.create_one(obj, {})
    # Some changes can't be replaced back (e.g. an approved CSR): delete and create those again.
    now = copy.state()
    leftover = diff_states(before, now)
    if leftover:
        for effect in leftover:
            if effect["action"] == "changed":
                copy.delete(now[effect["object"]])
                copy.create_one(before[effect["object"]], {})
        leftover = diff_states(before, copy.state())
    if leftover:
        raise CopyError("the copy could not be put back; first difference: " + json.dumps(leftover[0])[:300])


def diff_states(before, after):
    """The effects that turn one whole state into another: created, deleted and changed objects."""
    found = []
    for key in sorted(set(before) | set(after)):
        if key not in after:
            found.append({"object": key, "action": "deleted"})
        elif key not in before:
            found.append({"object": key, "action": "created", "body": clean(after[key])})
        else:
            changes = changes_between(before[key], after[key])
            if changes:
                found.append({"object": key, "action": "changed", "changes": changes})
    return found


def changes_between(before, after):
    """The fields that differ between two versions of one object."""
    changes = []
    diff(before, after, "", changes)
    return changes


def diff(before, after, path, out):
    """Add each field that differs to `out`, as {"field", "before", "after"}."""
    if path in IGNORED:
        return
    if isinstance(before, dict) and isinstance(after, dict):
        for key in sorted(set(before) | set(after)):
            child = key
            if path != "":
                child = path + "." + key
            diff(before.get(key, MISSING), after.get(key, MISSING), child, out)
    elif isinstance(before, list) and isinstance(after, list) and len(before) == len(after):
        for i in range(len(before)):
            diff(before[i], after[i], path + "[" + str(i) + "]", out)
    elif before != after:
        out.append({"field": path, "before": before, "after": after})


def with_flags(words, extra):
    """Put extra kubectl flags before "--": the words after it belong to the container's command."""
    cut = len(words)
    if "--" in words:
        cut = words.index("--")
    return words[:cut] + extra + words[cut:]


def api_group(api_version):
    """'apps/v1' → 'apps'; 'v1' → '' (the core group)."""
    if "/" in api_version:
        return api_version.split("/")[0]
    return ""


def last_line(text):
    lines = text.strip().splitlines()
    if not lines:
        return ""
    return lines[-1]
