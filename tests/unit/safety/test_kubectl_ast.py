import pytest

from argus.safety.command.kubectl_ast import CommandAST, ParseError, build, objects
from argus.safety.command.kubectl_grammar import COMMANDS, GLOBAL

# The grammar came from kubectl's own help text (scripts/gen_kubectl_grammar.py)


def test_grammar_holds_kubectls_flag_kinds():
    assert GLOBAL["short"]["n"] == "namespace"
    assert COMMANDS["scale"]["flags"]["replicas"] == "value"
    assert COMMANDS["delete"]["flags"]["force"] == "bool"
    assert COMMANDS["delete"]["flags"]["filename"] == "list"
    assert COMMANDS["delete"]["flags"]["cascade"] == "optional"
    assert COMMANDS["top"]["subcommands"]["pods"] == "pod"


# Command paths: subcommands, nested subcommands and aliases


def test_a_subcommand_is_part_of_the_path():
    tree = build("kubectl rollout restart deployment/payment-api -n prod")
    assert tree == CommandAST(("rollout", "restart"), {"namespace": "prod"}, ("deployment/payment-api",))
    assert tree.verb == "rollout restart"


def test_aliases_resolve_to_the_command_name():
    assert build("kubectl top pods -n hr").path == ("top", "pod")
    assert build("kubectl create deploy web --image=nginx -n hr").path == ("create", "deployment")


def test_a_nested_subcommand_and_a_repeated_list_flag():
    tree = build("kubectl create secret generic db --from-literal=user=a --from-literal=pass=b -n hr")
    assert tree.path == ("create", "secret", "generic")
    assert tree.args == ("db",)
    assert tree.flags == {"from-literal": ["user=a", "pass=b"], "namespace": "hr"}


def test_global_flags_can_come_before_the_command():
    tree = build("kubectl -n hr --context kind-x get pods")
    assert tree.path == ("get",)
    assert tree.flags == {"namespace": "hr", "context": "kind-x"}
    assert tree.args == ("pods",)


# Flags: read with the grammar of the command they belong to


def test_one_short_flag_means_different_things_per_command():
    assert build("kubectl logs geo -f -n hr").flags == {"follow": "true", "namespace": "hr"}
    assert build("kubectl delete -f app.yaml").flags == {"filename": ["app.yaml"]}


def test_a_bool_flag_does_not_take_the_next_word():
    tree = build("kubectl delete --force pod geo -n hr")
    assert tree.flags == {"force": "true", "namespace": "hr"}
    assert tree.args == ("pod", "geo")


def test_a_value_flag_takes_a_negative_number():
    tree = build("kubectl scale deploy geo --replicas -1 -n hr")
    assert tree.flags == {"replicas": "-1", "namespace": "hr"}
    assert tree.args == ("deploy", "geo")


def test_an_optional_flag_takes_a_value_only_after_equals():
    assert build("kubectl delete --cascade pod geo").args == ("pod", "geo")
    assert build("kubectl delete --cascade pod geo").flags == {"cascade": ""}
    assert build("kubectl delete pod geo --dry-run=server").flags == {"dry-run": "server"}


def test_short_flags_joined_or_with_a_glued_value():
    assert build("kubectl run tmp --image=busybox -it").flags == {
        "image": "busybox",
        "stdin": "true",
        "tty": "true",
    }
    assert build("kubectl get pods -nprod").flags == {"namespace": "prod"}
    assert build("kubectl get pods -n=prod").flags == {"namespace": "prod"}


def test_words_after_dashdash_are_arguments_not_flags():
    tree = build("kubectl exec geo -n hr -- ls -l")
    assert tree.args == ("geo", "ls", "-l")
    assert tree.dash_at == 1
    assert tree.flags == {"namespace": "hr"}


def test_a_read_command_with_many_flags():
    tree = build(
        "kubectl get pods -n prod -l app=payment --field-selector=status.phase=Failed "
        "-o jsonpath='{.items[*].metadata.name}'"
    )
    assert tree.path == ("get",)
    assert tree.flags == {
        "namespace": "prod",
        "selector": "app=payment",
        "field-selector": "status.phase=Failed",
        "output": "jsonpath={.items[*].metadata.name}",
    }


# Failure paths: kubectl would reject these too


@pytest.mark.parametrize(
    ("command", "reason_part"),
    [
        ("kubectl get pods --bogus", "unknown flag --bogus"),
        ("kubectl get pods -Z", "unknown flag -Z"),
        ("kubectl logs geo --replicas=2", "unknown flag --replicas"),
        ("kubectl frobnicate pod geo", "unknown command 'frobnicate' for kubectl"),
        ("kubectl rollout explode deploy/geo", "unknown command 'explode' for kubectl rollout"),
        ("kubectl --force delete pod geo", "unknown command 'pod'"),
        ("kubectl scale deploy geo --replicas", "--replicas needs a value"),
        ("kubectl get pods -n", "-n needs a value"),
        ("kubectl scale deploy geo --replicas=1 --replicas=5", "--replicas is given twice"),
        ("kubectl -n hr", "no kubectl subcommand"),
        ("helm uninstall geo", "not a kubectl command"),
        ("kubectl get 'pods", "unbalanced quotes"),
    ],
)
def test_commands_kubectl_would_reject_raise_parse_error(command, reason_part):
    with pytest.raises(ParseError, match=reason_part):
        build(command)


# objects(): kubectl's two ways to name objects


def test_objects_reads_type_then_names():
    assert objects(["Pods", "a", "b"]) == [("pods", "a"), ("pods", "b")]


def test_objects_reads_type_slash_name_pairs():
    assert objects(["pod/a", "svc/b"]) == [("pod", "a"), ("svc", "b")]


def test_objects_with_types_only_has_empty_names():
    assert objects(["pods,svc"]) == [("pods", ""), ("svc", "")]
    assert objects([]) == []


@pytest.mark.parametrize(
    "args",
    [["pod/a", "b"], ["pods", "svc/b"], ["pods,svc", "a"], ["pod/"], ["/a"], ["pods,", "a"], ["a/b/c"]],
)
def test_objects_rejects_mixed_or_broken_forms(args):
    with pytest.raises(ParseError):
        objects(args)
