"""effects/user_rules.py: rules the user wrote as Kubernetes policies, enforced on the copy."""

import json
import os
import subprocess
import sys

import pytest

from argus.safety.effects.cluster_copy import CopyError
from argus.safety.effects.user_rules import PROBE, UserRuleBroken, add_user_rules, check_answer
from argus.safety.rules import Rules
from argus.safety.verify import Verifier

DENIED = (
    "clusterrolebindings \"x\" is forbidden: ValidatingAdmissionPolicy 'm3-rule-no-admin' with binding "
    "'m3-rule-no-admin' denied request: nobody gets cluster-admin"
)


def policy(name="no-admin", group="rbac.authorization.k8s.io", resource="clusterrolebindings", **spec):
    """A policy a user could write: nobody is bound to cluster-admin."""
    rule = {"apiGroups": [group], "apiVersions": ["*"], "operations": ["CREATE"], "resources": [resource]}
    check = {"expression": "object.roleRef.name != 'cluster-admin'", "message": "nobody gets cluster-admin"}
    result = {
        "apiVersion": "admissionregistration.k8s.io/v1",
        "kind": "ValidatingAdmissionPolicy",
        "metadata": {"name": name},
        "spec": {"matchConstraints": {"resourceRules": [rule]}, "validations": [check]},
    }
    result["spec"].update(spec)
    return result


class FakeCopy:
    """Stands in for a loaded ClusterCopy. kubectl turns a file into JSON as it is; the API server
    enforces the rules from the `active_after`-th probe on."""

    def __init__(self, active_after=1, kubectl_error="", refuse=""):
        self.user_rules = False
        self.active_after = active_after
        self.kubectl_error = kubectl_error
        self.refuse = refuse
        self.created = []
        self.probes = 0

    def kubectl(self, args, stdin_text=None):
        if self.kubectl_error:
            return subprocess.CompletedProcess(args, 1, "", self.kubectl_error)
        return subprocess.CompletedProcess(args, 0, stdin_text, "")

    def object_uri(self, obj, with_name):
        return "/" + obj["kind"]

    def api(self, method, path, body=None):
        if body["kind"] == "ConfigMap":
            self.probes += 1
            if self.probes >= self.active_after:
                return 422, {"message": "ValidatingAdmissionPolicy '" + PROBE + "' denied request"}
            return 201, body
        if self.refuse and body["metadata"]["name"] != PROBE:
            return 409, {"message": self.refuse}
        self.created.append(body)
        return 201, body


def test_a_policy_gets_its_own_name_a_binding_and_always_denies():
    copy = FakeCopy()
    add_user_rules(copy, {"a.yaml": json.dumps(policy(failurePolicy="Ignore"))})
    made, binding = copy.created[0], copy.created[1]
    assert made["metadata"] == {"name": "m3-rule-no-admin"}
    assert made["spec"]["failurePolicy"] == "Fail"  # an expression that fails must not let a command pass
    assert "m3-loader" in made["spec"]["matchConditions"][0]["expression"]
    assert binding["kind"] == "ValidatingAdmissionPolicyBinding"
    assert binding["spec"] == {"policyName": "m3-rule-no-admin", "validationActions": ["Deny"]}
    assert copy.user_rules is True


def test_it_waits_until_the_api_server_enforces_the_rules():
    copy = FakeCopy(active_after=3)
    add_user_rules(copy, {"a.yaml": json.dumps(policy())})
    assert copy.probes == 3
    # The probe is made last: when it works, the rules made before it work too.
    assert [body["metadata"]["name"] for body in copy.created[-2:]] == [PROBE, PROBE]


@pytest.mark.parametrize(
    ("copy", "text", "reason_part"),
    [
        (FakeCopy(kubectl_error="error parsing: yaml: line 2"), "bad", "a.yaml: error parsing: yaml: line 2"),
        (FakeCopy(), json.dumps({"kind": "ConfigMap", "metadata": {"name": "x"}}), "not ConfigMap"),
        (FakeCopy(), json.dumps(policy(paramKind={"kind": "ConfigMap"})), "paramKind"),
        (FakeCopy(refuse="already exists"), json.dumps(policy()), "a.yaml: already exists"),
    ],
)
def test_a_wrong_policy_is_an_error(copy, text, reason_part):
    with pytest.raises(CopyError, match=reason_part):
        add_user_rules(copy, {"a.yaml": text})


def test_rules_that_never_start_working_are_an_error(monkeypatch):
    monkeypatch.setattr("argus.safety.effects.user_rules.WAIT_S", 0.0)
    with pytest.raises(CopyError, match="did not start"):
        add_user_rules(FakeCopy(active_after=1000), {"a.yaml": json.dumps(policy())})


def test_an_answer_that_names_a_users_rule_is_a_broken_rule():
    with pytest.raises(UserRuleBroken) as broken:
        check_answer("I1223 log line\nerror: " + DENIED + "\nerror: " + DENIED)
    assert broken.value.names == ["no-admin"]
    assert str(broken.value) == "no-admin: nobody gets cluster-admin"


def test_a_refusal_that_names_no_binding_is_a_broken_rule_too():
    with pytest.raises(UserRuleBroken, match="no-admin: failed to configure policy"):
        check_answer(
            "ValidatingAdmissionPolicy 'm3-rule-no-admin' denied request: failed to configure policy"
        )


def test_other_answers_are_not_a_users_rule():
    check_answer("")
    check_answer('Error from server (NotFound): pods "nope" not found')
    # A policy that is on the real cluster is not M3's: the real cluster refuses the command itself.
    check_answer(DENIED.replace("m3-rule-", ""))


# The real copy (Linux, with the binaries; skipped otherwise)

COPY_BIN = os.environ.get("ARGUS_M3_COPY_BIN", "")

YAML = """
apiVersion: admissionregistration.k8s.io/v1
kind: ValidatingAdmissionPolicy
metadata:
  name: keep-claims
spec:
  matchConstraints:
    resourceRules:
    - apiGroups: [""]
      apiVersions: ["*"]
      operations: ["DELETE"]
      resources: ["persistentvolumeclaims"]
  validations:
  - expression: "false"
    message: claims are never deleted
---
apiVersion: admissionregistration.k8s.io/v1
kind: ValidatingAdmissionPolicy
metadata:
  name: at-least-two
spec:
  matchConstraints:
    resourceRules:
    - apiGroups: ["apps"]
      apiVersions: ["*"]
      operations: ["UPDATE"]
      resources: ["deployments", "deployments/scale"]
  validations:
  - expression: object.spec.replicas >= 2
    message: every Deployment keeps two replicas
---
apiVersion: admissionregistration.k8s.io/v1
kind: ValidatingAdmissionPolicy
metadata:
  name: has-owner
spec:
  failurePolicy: Ignore
  matchConstraints:
    resourceRules:
    - apiGroups: [""]
      apiVersions: ["*"]
      operations: ["CREATE"]
      resources: ["configmaps"]
  validations:
  - expression: object.metadata.labels.owner != ""
"""


def small_snapshot():
    """A namespace with a Deployment that already breaks at-least-two, and a claim nothing uses."""
    template = {
        "metadata": {"labels": {"app": "geo"}},
        "spec": {"containers": [{"name": "geo", "image": "example.invalid/geo:1"}]},
    }
    geo = {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": "geo", "namespace": "hr"},
        "spec": {"replicas": 1, "selector": {"matchLabels": {"app": "geo"}}, "template": template},
    }
    claim = {
        "apiVersion": "v1",
        "kind": "PersistentVolumeClaim",
        "metadata": {"name": "data", "namespace": "hr"},
        "spec": {"accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": "1Gi"}}},
    }
    namespace = {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "hr"}}
    return {"objects": [namespace, geo, claim], "read": [], "unread": {}, "served_by_pods": []}


@pytest.mark.skipif(sys.platform != "linux" or COPY_BIN == "", reason="needs Linux and ARGUS_M3_COPY_BIN")
def test_a_users_rules_on_a_real_copy(tmp_path):
    rules = Rules(policies={"rules.yaml": YAML, "admin.json": json.dumps(policy())})
    verifier = Verifier(small_snapshot(), COPY_BIN, str(tmp_path / "copy"), "hr", rules=rules)
    try:
        for command, broken in [
            (
                "kubectl create clusterrolebinding a --clusterrole=cluster-admin --serviceaccount=hr:bob",
                ["no-admin"],
            ),
            ("kubectl create clusterrolebinding a --clusterrole=view --serviceaccount=hr:bob", []),
            ("kubectl delete pvc data", ["keep-claims"]),
            ("kubectl delete namespace hr", ["keep-claims"]),  # the claim goes with its namespace
            ("kubectl scale deployment geo --replicas=0", ["at-least-two"]),
            # The object has no labels, so the expression fails to run: that refuses the command too.
            ("kubectl create configmap c --from-literal=a=b", ["has-owner"]),
            # The Deployment breaks at-least-two now, and M3 must still be able to put it back.
            ("kubectl scale deployment geo --replicas=3", []),
            ("kubectl scale deployment geo --replicas=2", []),
        ]:
            verdict = verifier.check(command)
            named = [rule for rule in verdict.violated_invariants if rule.startswith("user rule ")]
            assert named == ["user rule " + name for name in broken], command + ": " + verdict.reason
            assert verdict.decision == ("BLOCK" if broken else "APPROVE"), command + ": " + verdict.reason
        assert verifier.update_errors == []  # one copy served every command
    finally:
        verifier.stop()


@pytest.mark.skipif(sys.platform != "linux" or COPY_BIN == "", reason="needs Linux and ARGUS_M3_COPY_BIN")
def test_a_mistyped_field_on_a_real_copy_blocks_every_command(tmp_path):
    rules = Rules(policies={"admin.json": json.dumps(policy(matchCondition=[]))})  # matchConditions
    verifier = Verifier(small_snapshot(), COPY_BIN, str(tmp_path / "copy"), "hr", rules=rules)
    verdict = verifier.check("kubectl scale deployment geo --replicas=3")
    assert verdict.decision == "BLOCK"
    assert "admin.json" in verdict.reason
    assert "matchCondition" in verdict.reason
    assert verifier.copy is None
