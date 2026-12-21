import pytest

from argus.safety.command.parser import Action, ParseError, parse, resource

# wait and cp out of a pod: nothing in the cluster changes (plans/M3_flow.md §3.2, group A)


def test_wait_changes_nothing():
    action = parse("kubectl wait deploy/geo --for=condition=Available --timeout=60s -n hr")
    assert action == Action("wait", "deploy", "geo", "hr", {"change": "none"})


def test_wait_with_kind_and_name_as_two_words():
    action = parse("kubectl wait pod geo-1 -n hr --for=delete")
    assert action == Action("wait", "pod", "geo-1", "hr", {"change": "none"})


def test_cp_out_of_a_pod_changes_nothing():
    action = parse("kubectl cp geo-1:/tmp/log.txt log.txt -n hr -c geo")
    assert action == Action("cp", "pod", "geo-1", "hr", {"change": "none"})


# edit: the named object can end up in any state (group B, "havoc")


def test_edit_of_a_deployment_is_an_unknown_change():
    action = parse("kubectl edit deploy geo -n hr")
    assert action == Action("edit", "deployment", "geo", "hr", {"change": "unknown"})


def test_edit_of_a_pod_is_an_unknown_change():
    action = parse("kubectl edit po/geo-1 --namespace=hr")
    assert action == Action("edit", "pod", "geo-1", "hr", {"change": "unknown"})


def test_flag_forms_kubectl_accepts_give_the_same_action():
    expected = Action("edit", "deployment", "geo", "hr", {"change": "unknown"})
    assert parse("kubectl -n hr edit deploy geo") == expected
    assert parse("kubectl edit deploy geo -nhr") == expected
    assert parse("kubectl edit deployments/geo -n=hr") == expected


# Failure paths: every one raises ParseError, so the command is blocked


@pytest.mark.parametrize(
    ("command", "reason_part"),
    [
        ("kubectl cp log.txt geo-1:/tmp/log.txt -n hr", "cp into a pod"),
        ("kubectl cp geo-1:/a geo-2:/b -n hr", "cp into a pod"),
        ("kubectl cp a.txt b.txt -n hr", "needs a pod as its source"),
        ("kubectl cp hr/geo-1:/tmp/log.txt log.txt -n hr", "not as NAMESPACE/POD"),
        ("kubectl cp :/tmp/log.txt log.txt -n hr", "not as NAMESPACE/POD"),
        ("kubectl cp geo-1:/tmp/log.txt -n hr", "a source and a destination"),
        ("kubectl edit svc geo -n hr", "edit of svc is not modelled"),
        ("kubectl edit configmap geo -n hr", "not modelled"),
        ("kubectl edit deploy geo", "must give -n"),
        ("kubectl edit deploy geo -n ''", "must give -n"),
        ("kubectl wait deploy/geo --for=condition=Available", "must give -n"),
        ("kubectl edit deploy geo -n hr -o yaml", "--output isn't modelled for kubectl edit"),
        ("kubectl edit deploy geo -n hr --save-config=true", "--save-config isn't modelled"),
        ("kubectl wait --all -n hr --for=delete pods", "--all isn't modelled for kubectl wait"),
        ("kubectl --context prod edit deploy geo -n hr", "--context isn't modelled"),
        ("kubectl edit deploy geo -n hr --bogus", "unknown flag --bogus"),
        ("kubectl edit deploy geo -n hr -n kube-system", "given twice"),
        ("kubectl edit deploy geo -n", "needs a value"),
        ("kubectl edit deploy -n hr", "TYPE NAME or TYPE/NAME"),
        ("kubectl edit deploy geo other -n hr", "TYPE NAME or TYPE/NAME"),
        ("kubectl edit deploy geo -n hr -- other", "TYPE NAME or TYPE/NAME"),
        ("kubectl edit deploy/geo/x -n hr", "TYPE/NAME"),
        ("kubectl exec geo-1 -n hr -- ls", "kubectl exec is not supported yet"),
        ("kubectl scale deploy geo --replicas=2 -n hr", "kubectl scale is not supported yet"),
        ("kubectl rollout restart deploy/geo -n hr", "kubectl rollout restart is not supported yet"),
        ("kubectl -n hr", "no kubectl subcommand"),
        ("helm uninstall geo", "not a kubectl command"),
        ("kubectl edit deploy 'geo -n hr", "unbalanced quotes"),
    ],
)
def test_commands_m3_cannot_read_raise_parse_error(command, reason_part):
    with pytest.raises(ParseError, match=reason_part):
        parse(command)


# The shared helpers


def test_resource_reads_both_forms_and_lowers_the_kind():
    assert resource(["Deploy/geo"]) == ("deploy", "geo")
    assert resource(["Deploy", "geo"]) == ("deploy", "geo")


def test_resource_rejects_an_empty_part():
    with pytest.raises(ParseError):
        resource(["deploy/"])


def test_resource_rejects_more_than_one_object():
    with pytest.raises(ParseError, match="one object"):
        resource(["deploy/a", "deploy/b"])
