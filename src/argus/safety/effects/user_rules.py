"""The user's own rules: Kubernetes ValidatingAdmissionPolicy files, enforced on M3's copy.

    add_user_rules(copy, policies)   put them on a loaded copy and wait until its API server uses them
    check_answer(text)               raise UserRuleBroken if the API server refused because of one

The copy's API server checks the rules itself, so M3 needs no code for any one rule. M3 changes each
policy in four ways when it puts it on the copy:
- its name starts with "m3-rule-", so a refusal by the user's rule (BLOCK) can be told from a refusal
  by a policy of the real cluster (the real cluster refuses too, so nothing changes);
- it is bound to the whole cluster with the action Deny;
- an expression that fails to run also refuses the command (failurePolicy Fail);
- it doesn't apply to M3's own writes (user LOADER), which load the copy and put it back.
"""

import re
import time

from argus.safety.effects.cluster_copy import LOADER, CopyError, json_objects

API_VERSION = "admissionregistration.k8s.io/v1"
PREFIX = "m3-rule-"
PROBE = "m3-rules-probe"

# How long the API server may take to start using the rules (0.7 s when tried on 23/12).
WAIT_S = 30.0

# "ValidatingAdmissionPolicy 'NAME' with binding 'BINDING' denied request: MESSAGE". The API server
# leaves the binding out when the policy itself fails.
DENIAL = re.compile("ValidatingAdmissionPolicy '" + PREFIX + "([^']*)'.*? denied request: (.*)")


class UserRuleBroken(Exception):
    """The command breaks a rule the user wrote. M3 blocks it."""

    def __init__(self, names, text):
        super().__init__(text)
        self.names = names


def check_answer(text):
    """Raise UserRuleBroken if an answer of the copy's API server names one of the user's rules."""
    messages = {}
    for name, message in DENIAL.findall(text):
        messages[name] = message.strip()
    if messages:
        parts = []
        for name, message in messages.items():
            parts.append(name + ": " + message)
        raise UserRuleBroken(list(messages), "; ".join(parts))


def add_user_rules(copy, policies):
    """Put the user's rules (file name -> text) on the copy. Raises CopyError if one is wrong."""
    for file in sorted(policies):
        # kubectl reads the file (YAML or JSON, one or more policies) and prints it as JSON.
        proc = copy.kubectl(["create", "--dry-run=client", "-o", "json", "-f", "-"], policies[file])
        if proc.returncode != 0:
            raise CopyError("user rules, " + file + ": " + proc.stderr.strip()[-300:])
        for policy in json_objects(proc.stdout):
            check_policy(policy, file)
            not_the_loader = {
                "name": "not-m3-itself",
                "expression": "request.userInfo.username != '" + LOADER + "'",
            }
            spec = policy["spec"]
            spec["failurePolicy"] = "Fail"
            spec["matchConditions"] = [not_the_loader] + spec.get("matchConditions", [])
            add_policy(copy, PREFIX + policy["metadata"].get("name", ""), spec, file)
    wait_until_used(copy)
    copy.user_rules = True


def check_policy(policy, file):
    """Raise CopyError if M3 can't use this object as a rule."""
    if policy["kind"] == "ValidatingAdmissionPolicyBinding":
        raise CopyError(
            "user rules, " + file + ": leave the ValidatingAdmissionPolicyBinding out: M3 applies each policy"
            " to the whole cluster. Limit it with the policy's matchConstraints or matchConditions"
        )
    if policy["kind"] != "ValidatingAdmissionPolicy":
        raise CopyError("user rules, " + file + ": must be ValidatingAdmissionPolicy, not " + policy["kind"])
    if policy["apiVersion"] != API_VERSION:
        raise CopyError("user rules, " + file + ": apiVersion must be " + API_VERSION)
    if not isinstance(policy.get("spec"), dict):
        raise CopyError("user rules, " + file + ": the policy has no spec")
    if "paramKind" in policy["spec"]:
        raise CopyError(
            "user rules, " + file + ": paramKind is not supported; write the values in the policy"
        )


def add_policy(copy, name, spec, file):
    """Create one policy and the binding that turns it on for the whole cluster."""
    policy = {"kind": "ValidatingAdmissionPolicy", "spec": spec}
    binding = {
        "kind": "ValidatingAdmissionPolicyBinding",
        "spec": {"policyName": name, "validationActions": ["Deny"]},
    }
    for body in [policy, binding]:
        body["apiVersion"] = API_VERSION
        body["metadata"] = {"name": name}
        # Strict: a mistyped field is an error. By default the API server drops it.
        status, answer = copy.api("POST", copy.object_uri(body, False) + "?fieldValidation=Strict", body)
        if status >= 300:
            raise CopyError("user rules, " + file + ": " + answer.get("message", "HTTP " + str(status))[:300])


def wait_until_used(copy):
    """Wait until the API server uses the rules: a new one takes a moment.

    The probe is a rule that refuses one ConfigMap name, and it is made last. The API server reads
    policies and bindings in the order they were made, so once it refuses the probe's ConfigMap, it
    uses every rule made before it too.
    """
    rule = {"apiGroups": [""], "apiVersions": ["v1"], "operations": ["CREATE"], "resources": ["configmaps"]}
    spec = {
        "failurePolicy": "Fail",
        "matchConstraints": {"resourceRules": [rule]},
        "validations": [{"expression": "object.metadata.name != '" + PROBE + "'"}],
    }
    add_policy(copy, PROBE, spec, PROBE)
    config_map = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": PROBE, "namespace": "default"},
    }
    deadline = time.monotonic() + WAIT_S
    while True:
        status, answer = copy.api("POST", copy.object_uri(config_map, False) + "?dryRun=All", config_map)
        if status >= 400 and "ValidatingAdmissionPolicy '" + PROBE + "'" in answer.get("message", ""):
            return
        if time.monotonic() >= deadline:
            raise CopyError("the user's rules did not start working within " + str(WAIT_S) + " s")
        time.sleep(0.1)
