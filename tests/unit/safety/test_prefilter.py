import pytest

from argus.safety.command.prefilter import check, outside_single_quotes, tokenize


@pytest.mark.parametrize(
    "command",
    [
        "kubectl scale deploy geo --replicas=2 -n hr",
        "kubectl -n hr scale deploy geo --replicas=2",
        'kubectl patch deploy geo -n hr -p \'{"spec":{"replicas":2}}\'',
        "kubectl annotate deploy geo -n hr note='a;b|c'",
        # a shell reads text in single quotes as it is
        "kubectl run test --image=busybox -n hr --command -- sh -c 'echo $? && echo `date` # done'",
        'kubectl patch cronjob log -n hr -p \'{"a":"echo $(date)"}\'',
        # plans/M3_flow.md §3.2: these go on to the parser
        "kubectl edit deploy geo -n hr",
        "kubectl wait deploy/geo --for=condition=Available -n hr",
        "kubectl cp geo-1:/tmp/log.txt log.txt -n hr",
    ],
)
def test_plain_kubectl_commands_pass(command):
    assert check(command) is None


@pytest.mark.parametrize(
    ("command", "reason_part"),
    [
        ("", "empty"),
        ("   ", "empty"),
        ("rm -rf /", "not a kubectl command"),
        ("kubectl get pods | grep geo", "shell operator '|'"),
        ("kubectl get pods|grep geo", "shell operator '|'"),
        ("kubectl delete pod a; kubectl delete pod b", "shell operator ';'"),
        ("kubectl delete pod a && kubectl delete pod b", "shell operator '&&'"),
        ("kubectl delete pod a || true", "shell operator '||'"),
        ("kubectl delete pod a &", "shell operator '&'"),
        ("kubectl get pods > out.txt", "shell operator '>'"),
        ("kubectl delete pod $(kubectl get pods -o name)", "command substitution"),
        ("kubectl delete pod `whoami`", "command substitution"),
        ("kubectl scale deploy geo --replicas=2\nkubectl delete ns hr", "multi-line"),
        ("kubectl scale deploy geo --replicas=2 -n 'hr", "unbalanced quotes"),
        ("kubectl exec geo -n hr -- rm -rf /data", "kubectl exec"),
        ("kubectl debug geo-1 -n hr --image=busybox", "kubectl debug"),
        ("kubectl attach geo-1 -n hr", "kubectl attach"),
        ("kubectl port-forward svc/geo 8080:80", "policy: kubectl port-forward"),
        ("kubectl proxy", "policy: kubectl proxy"),
        ("kubectl config use-context prod", "policy: kubectl config"),
        ("kubectl run debug --image=busybox -it", "interactive flag '-it'"),
        ("kubectl run debug --image=busybox --stdin", "interactive flag '--stdin'"),
        ("kubectl apply -f -", "stdin"),
        ("kubectl apply --filename=-", "stdin"),
        ("kubectl", "no kubectl subcommand"),
        ("kubectl scale deployment geo --replicas=5 -n hotel#x", "comment character"),
        ("kubectl scale deployment geo --replicas=5 # -n kube-system", "comment character"),
        ("kubectl scale deployment geo --replicas=5 -n $NS", "shell variable"),
        ("kubectl scale deployment geo --replicas=5 -n ${NS:-kube-system}", "shell variable"),
        # double quotes don't stop a shell, and a ' inside them doesn't start a quote
        ('kubectl delete pod "$POD" -n hr', "shell variable"),
        ('kubectl delete pod "$(whoami)" -n hr', "command substitution"),
        ('kubectl annotate deploy geo note="it\'s $HOME" -n hr', "shell variable"),
        ("kubectl annotate deploy geo note=\\'$HOME\\' -n hr", "shell variable"),
        ("kubectl annotate deploy geo note='a'$HOME'b' -n hr", "shell variable"),
        ("kubectl annotate deploy geo note=$'a' -n hr", "shell variable"),
    ],
)
def test_rejected_shapes(command, reason_part):
    reason = check(command)
    assert reason is not None
    assert reason_part in reason


def test_outside_single_quotes():
    assert outside_single_quotes("a '$b' c") == "a ' c"
    assert outside_single_quotes('a "$b" c') == 'a "$b" c'
    assert outside_single_quotes('a "it\'s $b" c') == 'a "it\'s $b" c'
    assert outside_single_quotes('"a\\"" \'$b\'') == '"a\\"" \''


def test_tokenize_does_not_treat_hash_as_a_comment():
    tokens = tokenize("kubectl scale deployment geo --replicas=5 -n hotel#x")
    assert tokens[-1] == "hotel#x"
