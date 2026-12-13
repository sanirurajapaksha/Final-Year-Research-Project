import pytest

from argus.diagnosis.core.readonly import NOT_READ_ONLY, SHOWS_SECRETS, blocked_reason, is_read_only

ALLOWED = [
    "kubectl get pods -n hotel -o wide",
    "kubectl -n hotel get svc mongodb-user -o yaml",
    "kubectl describe svc mongodb-user -n hotel",
    "kubectl logs deploy/user-service -n hotel --tail=50",
    "kubectl logs user-service-7d9 --previous -n hotel",
    "kubectl get events -n hotel --sort-by=.lastTimestamp",
    "kubectl top pods -n hotel",
    "kubectl get pods -n hotel -l app=user-service",
    "kubectl get pods -o jsonpath={.items[*].status.phase}",
    "kubectl auth can-i list pods",
    "kubectl get pods -A -o wide",
    "kubectl logs user-service-7d9 -c app -p -n hotel",
]

# What M2 may still learn about a Secret: that it exists, its type, its key count, its age, and when
# it last changed. None of these prints a value.
SECRET_DETAILS = [
    "kubectl get secrets -n hotel",
    "kubectl get secret mongodb-pass -n hotel -o wide",
    "kubectl get secrets -n hotel -o name",
    "kubectl get secret mongodb-pass -n hotel -o jsonpath={.metadata.creationTimestamp}",
    "kubectl get secret mongodb-pass -n hotel -o=jsonpath={.metadata.managedFields[*].time}",
    'kubectl get secrets -n hotel -o \'jsonpath={range .items[*]}{.metadata.name}{"\\t"}'
    '{.metadata.managedFields[*].time}{"\\n"}{end}\'',
    "kubectl get secrets -n hotel -o custom-columns="
    "NAME:.metadata.name,CHANGED:.metadata.managedFields[*].time",
    "kubectl get secrets -n hotel -o custom-columns=NAME:metadata.name,TYPE:{.type}",
    "kubectl explain secret",
    "kubectl auth can-i get secrets -n hotel",
    "kubectl events -n hotel --for secret/mongodb-pass",
    # not Secrets, although the word appears
    "kubectl get configmap app-config -n hotel -o yaml",
    "kubectl get pods -n secrets -o yaml",
    "kubectl get pods -n hotel -l app=secret-store -o yaml",
]

SECRET_VALUES = {
    "yaml": "kubectl get secret mongodb-pass -n hotel -o yaml",
    "json": "kubectl get secrets -n hotel -o json",
    "-ojson": "kubectl get secrets -n hotel -ojson",
    "--output=yaml": "kubectl get secret mongodb-pass --output=yaml",
    "--output yaml": "kubectl get secret mongodb-pass --output yaml",
    "namespace first": "kubectl -n hotel get secret mongodb-pass -o yaml",
    "type/name": "kubectl get secret/mongodb-pass -n hotel -o yaml",
    "in a list": "kubectl get pods,secrets -n hotel -o yaml",
    "full name": "kubectl get secrets.v1. -n hotel -o json",
    "kind name": "kubectl get Secret mongodb-pass -o yaml",
    "jsonpath data": "kubectl get secret mongodb-pass -o jsonpath={.data.password}",
    "jsonpath whole item": "kubectl get secrets -o jsonpath={.items[0]}",
    "jsonpath list": "kubectl get secrets -o jsonpath={.items}",
    "jsonpath metadata": "kubectl get secret mongodb-pass -o jsonpath={.metadata}",
    # kubectl apply keeps a full copy of the Secret, data included, in an annotation
    "jsonpath annotations": "kubectl get secret mongodb-pass -o jsonpath={.metadata.annotations}",
    "jsonpath recursion": "kubectl get secret mongodb-pass -o jsonpath={..password}",
    "jsonpath root": "kubectl get secret mongodb-pass -o jsonpath={$.data}",
    "jsonpath filter": "kubectl get secrets -o jsonpath={.items[?(@.data.password)].metadata.name}",
    "jsonpath range data": "kubectl get secrets -o 'jsonpath={range .items[*]}{.data}{end}'",
    "jsonpath unpaired brace": "kubectl get secret mongodb-pass -o jsonpath={.metadata.name}{.data",
    "jsonpath-as-json": "kubectl get secret mongodb-pass -o jsonpath-as-json={.data}",
    "jsonpath-file": "kubectl get secret mongodb-pass -o jsonpath-file=p.txt",
    "custom-columns data": "kubectl get secrets -o custom-columns=PASSWORD:.data.password",
    "custom-columns one bad": "kubectl get secrets -o custom-columns=NAME:.metadata.name,P:.data.password",
    "custom-columns-file": "kubectl get secrets -o custom-columns-file=c.txt",
    "go-template": "kubectl get secret mongodb-pass -o go-template={{.data.password}}",
    "--template": "kubectl get secret mongodb-pass --template={{.data.password}}",
    "--template with jsonpath": "kubectl get secret mongodb-pass -o jsonpath --template={.data}",
    # describe prints a service-account token's value in full
    "describe": "kubectl describe secret default-token -n hotel",
    "describe all of them": "kubectl describe secrets -n hotel",
}

WAYS_AROUND = {
    "raw API path": "kubectl get --raw /api/v1/namespaces/hotel/secrets",
    "raw=": "kubectl get --raw=/api/v1/namespaces/hotel/secrets/mongodb-pass",
    "file or URL": "kubectl get --filename=https://example.com/s.yaml -o yaml",
    "file in a flag cluster": "kubectl get -fs.yaml -o yaml",
    "kustomize": "kubectl get -k overlays/dev -o yaml",
    "kustomize=": "kubectl get --kustomize=overlays/dev -o yaml",
    "verbose log": "kubectl get secrets -n hotel -v=9",
    "verbose log, long flag": "kubectl get secrets -n hotel --v=8",
}

BLOCKED = {
    # changes the cluster
    "delete": "kubectl delete pod x -n hotel",
    "patch": "kubectl patch svc a -p {}",
    "apply": "kubectl apply -f a.yaml",
    "scale": "kubectl scale deploy a --replicas=0",
    "edit": "kubectl edit svc a",
    "exec": "kubectl exec -it x -- sh",
    "auth reconcile": "kubectl auth reconcile -f x",
    "config": "kubectl config use-context dr",
    # never finishes
    "follow": "kubectl logs -f x",
    "watch": "kubectl get pods -w",
    "watch in a flag cluster": "kubectl get pods -Aw",
    # shell tricks
    "pipe": "kubectl get pods | grep x",
    "chain": "kubectl get pods; kubectl delete pod x",
    "subshell": "kubectl get pods $(whoami)",
    "redirect": "kubectl get pods > out.txt",
    "newline": "kubectl get pods\nkubectl delete pod x",
    # wrong cluster or identity
    "context": "kubectl --context dr get pods",
    "context=": "kubectl get pods --context=dr",
    "kubeconfig": "kubectl get pods --kubeconfig /tmp/k",
    "impersonate": "kubectl get pods --as admin",
    # not kubectl / malformed
    "rm": "rm -rf /",
    "helm": "helm list",
    "bare": "kubectl",
    "flags only": "kubectl -n hotel",
    "bad quotes": 'kubectl get pods "unclosed',
}


# ---------- happy path ----------


@pytest.mark.parametrize("cmd", ALLOWED)
def test_read_commands_are_allowed(cmd):
    assert is_read_only(cmd)


# ---------- failure paths ----------


@pytest.mark.parametrize("cmd", BLOCKED.values(), ids=BLOCKED.keys())
def test_unsafe_commands_are_blocked(cmd):
    assert not is_read_only(cmd)


def test_injection_from_logs_is_blocked():
    # what a prompt-injected LLM might produce after reading malicious log text
    assert not is_read_only("kubectl get pods -n hotel && kubectl delete ns hotel")


# ---------- Secrets: the details, never the values ----------


@pytest.mark.parametrize("cmd", SECRET_DETAILS)
def test_secret_details_without_values_are_allowed(cmd):
    assert blocked_reason(cmd) is None


@pytest.mark.parametrize("cmd", SECRET_VALUES.values(), ids=SECRET_VALUES.keys())
def test_reads_that_could_show_secret_values_are_blocked(cmd):
    assert not is_read_only(cmd)
    assert blocked_reason(cmd) == SHOWS_SECRETS


@pytest.mark.parametrize("cmd", WAYS_AROUND.values(), ids=WAYS_AROUND.keys())
def test_ways_around_the_secret_check_are_blocked(cmd):
    assert blocked_reason(cmd) == NOT_READ_ONLY


def test_the_reason_tells_a_write_from_a_secret_read():
    assert blocked_reason("kubectl delete secret mongodb-pass -n hotel") == NOT_READ_ONLY
    assert blocked_reason("kubectl get secret mongodb-pass -n hotel -o yaml") == SHOWS_SECRETS
    assert blocked_reason("kubectl get secret mongodb-pass -n hotel") is None
