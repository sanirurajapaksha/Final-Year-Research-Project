import pytest

from argus.safety.verify import verify

# An empty cluster, in the shape effects.cluster_copy.read_snapshot returns.
SNAPSHOT = {"objects": [], "read": [], "unread": {}, "served_by_pods": []}


@pytest.mark.parametrize(
    ("command", "reason_part"),
    [
        ("", "empty command"),
        ("kubectl get pods | grep geo", "shell operator '|'"),
        ("kubectl delete pod $(kubectl get pods -o name)", "command substitution"),
        ("rm -rf /", "not a kubectl command"),
    ],
)
def test_prefilter_rejection_blocks_at_the_prefilter(command, reason_part):
    verdict = verify(command, SNAPSHOT)
    assert verdict.decision == "BLOCK"
    assert verdict.stage == "prefilter"
    assert verdict.reason.startswith("pre-filter: ")
    assert reason_part in verdict.reason
    assert verdict.z3_result is None
    assert verdict.counterexample is None
    assert "prefilter" in verdict.timings_ms


def test_command_that_passes_the_prefilter_is_still_blocked_until_the_next_steps_exist():
    verdict = verify("kubectl scale deploy geo --replicas=2 -n hr", SNAPSHOT)
    assert verdict.decision == "BLOCK"
    assert verdict.stage != "prefilter"
    assert "fail-closed" in verdict.reason
    assert verdict.z3_result is None
    assert "prefilter" in verdict.timings_ms


def test_verdict_keeps_the_command_byte_exact():
    command = "kubectl annotate deploy geo -n hr note='a;b|c'"
    assert verify(command, SNAPSHOT).command == command
