"""The command line, python -m argus.safety (plan v5 step 3). The Verifier is faked here."""

import json

import pytest

from argus.contracts.safety import Verdict
from argus.safety import __main__ as cli


def snapshot_file(tmp_path, namespace=None):
    snapshot = {"objects": [], "read": [], "unread": {}, "served_by_pods": []}
    if namespace is not None:
        snapshot["namespace"] = namespace
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps(snapshot), encoding="utf-8")
    return str(path)


class FakeVerifier:
    """Approves commands with "--replicas=3" and blocks the rest. Records what it was given."""

    made = []

    def __init__(self, snapshot, copy_bin, work_dir, namespace, timeout_s, memory_mb, rules):
        self.snapshot = snapshot
        self.rules = rules
        self.namespace = namespace
        self.copy_bin = copy_bin
        self.checked = []
        self.stopped = False
        self.copy = None
        self.load_errors = []
        self.setup_ms = {}
        FakeVerifier.made.append(self)

    def start(self):
        self.copy = FakeCopy()
        self.load_errors = ["Pod hr/geo-1-a: spec: field is immutable"]
        self.setup_ms = {"copy_start": 3000.0, "copy_load": 500.0}

    def check(self, command):
        self.checked.append(command)
        if "--replicas=3" in command:
            return Verdict(
                command=command,
                decision="APPROVE",
                reason="no rule can break (3 checked)",
                stage="solver",
                z3_result="unsat",
            )
        change = {"field": "spec.replicas", "before": 1, "after": 0}
        return Verdict(
            command=command,
            decision="BLOCK",
            reason="breaks I1 Deployment hr/geo",
            stage="solver",
            z3_result="sat",
            counterexample={"I1 Deployment hr/geo": {"replicas after": 0, "minimum": 1}},
            effects=[{"object": "Deployment hr/geo", "action": "changed", "changes": [change]}],
            timings_ms={"prefilter": 0.1, "effects": 200.0},
        )

    def stop(self):
        self.stopped = True


class FakeCopy:
    incomplete_kinds = {"Pod"}


@pytest.fixture
def fake_verifier(monkeypatch):
    FakeVerifier.made = []
    monkeypatch.setattr(cli, "Verifier", FakeVerifier)
    monkeypatch.setenv("ARGUS_M3_COPY_BIN", "/bin-dir")
    monkeypatch.delenv("ARGUS_M3_RULES", raising=False)
    return FakeVerifier


def test_the_copy_s_start_up_and_load_notes_are_shown_first_on_stderr(tmp_path, fake_verifier, capsys):
    cli.main(["--snapshot", snapshot_file(tmp_path), "kubectl scale deploy geo --replicas=3 -n hr"])
    err = capsys.readouterr().err
    assert "copy ready, time in ms: copy_start 3000.0, copy_load 500.0" in err
    assert "not loaded: Pod hr/geo-1-a: spec: field is immutable" in err
    assert "doesn't hold completely" in err
    assert "Pod" in err


def test_without_copy_binaries_it_exits_2(tmp_path, fake_verifier, monkeypatch, capsys):
    monkeypatch.delenv("ARGUS_M3_COPY_BIN")
    assert cli.main(["--snapshot", snapshot_file(tmp_path), "kubectl get pods"]) == 2
    assert "no copy binaries" in capsys.readouterr().err
    assert fake_verifier.made == []


def test_a_copy_that_does_not_start_exits_2(tmp_path, fake_verifier, monkeypatch, capsys):
    def failing_start(self):
        raise OSError("etcd not found")

    monkeypatch.setattr(FakeVerifier, "start", failing_start)
    assert cli.main(["--snapshot", snapshot_file(tmp_path), "kubectl get pods"]) == 2
    assert "the cluster copy could not start: OSError: etcd not found" in capsys.readouterr().err
    assert fake_verifier.made[0].stopped is True


def test_one_approved_command_exits_0(tmp_path, fake_verifier, capsys):
    code = cli.main(
        [
            "--snapshot",
            snapshot_file(tmp_path),
            "--copy-bin",
            "/bin-dir",
            "kubectl scale deploy geo --replicas=3 -n hr",
        ]
    )
    assert code == 0
    assert capsys.readouterr().out.startswith("APPROVE  (Z3: unsat, decided at: solver)")
    assert fake_verifier.made[0].stopped is True


def test_one_blocked_command_exits_1_and_shows_why(tmp_path, fake_verifier, capsys):
    code = cli.main(["--snapshot", snapshot_file(tmp_path), "kubectl scale deploy geo --replicas=0 -n hr"])
    out = capsys.readouterr().out
    assert code == 1
    assert "BLOCK  (Z3: sat, decided at: solver)" in out
    assert "why: breaks I1 Deployment hr/geo" in out
    assert "changed Deployment hr/geo" in out
    assert "spec.replicas: 1 -> 0" in out
    assert "counterexample, I1 Deployment hr/geo" in out
    assert "time in ms: prefilter 0.1, effects 200.0" in out


def test_json_output_is_the_whole_verdict(tmp_path, fake_verifier, capsys):
    cli.main(["--snapshot", snapshot_file(tmp_path), "--json", "kubectl scale deploy geo --replicas=0 -n hr"])
    verdict = json.loads(capsys.readouterr().out)
    assert verdict["decision"] == "BLOCK"
    assert verdict["z3_result"] == "sat"


def test_without_a_command_it_checks_each_typed_line_until_an_empty_one(
    tmp_path, fake_verifier, monkeypatch, capsys
):
    lines = iter(
        ["kubectl scale deploy geo --replicas=3 -n hr", "kubectl scale deploy geo --replicas=0 -n hr", ""]
    )

    def fake_input(prompt):
        return next(lines)

    monkeypatch.setattr("builtins.input", fake_input)
    code = cli.main(["--snapshot", snapshot_file(tmp_path)])
    out = capsys.readouterr().out
    assert code == 0
    assert len(fake_verifier.made[0].checked) == 2
    assert "APPROVE" in out
    assert "BLOCK" in out
    assert fake_verifier.made[0].stopped is True


def test_ctrl_d_ends_the_typed_commands(tmp_path, fake_verifier, monkeypatch):
    def end_of_input(prompt):
        raise EOFError

    monkeypatch.setattr("builtins.input", end_of_input)
    assert cli.main(["--snapshot", snapshot_file(tmp_path)]) == 0
    assert fake_verifier.made[0].checked == []


def test_the_namespace_comes_from_the_snapshot_file_or_the_flag(tmp_path, fake_verifier):
    cli.main(["--snapshot", snapshot_file(tmp_path, "hotel-reservation"), "kubectl get pods"])
    cli.main(["--snapshot", snapshot_file(tmp_path), "--namespace", "hr", "kubectl get pods"])
    cli.main(["--snapshot", snapshot_file(tmp_path), "kubectl get pods"])
    assert fake_verifier.made[0].namespace == "hotel-reservation"
    assert fake_verifier.made[1].namespace == "hr"
    assert fake_verifier.made[2].namespace == "default"


def test_a_missing_or_wrong_snapshot_file_exits_2(tmp_path, fake_verifier, capsys):
    wrong = tmp_path / "wrong.json"
    wrong.write_text("[1, 2]", encoding="utf-8")
    assert cli.main(["--snapshot", str(tmp_path / "missing.json"), "kubectl get pods"]) == 2
    assert cli.main(["--snapshot", str(wrong), "kubectl get pods"]) == 2
    assert "is not a snapshot" in capsys.readouterr().err
    assert fake_verifier.made == []


def test_a_snapshot_source_is_required():
    with pytest.raises(SystemExit) as stopped:
        cli.main(["kubectl get pods"])
    assert stopped.value.code == 2


def test_save_snapshot_needs_a_context(tmp_path):
    with pytest.raises(SystemExit) as stopped:
        cli.main(["--snapshot", snapshot_file(tmp_path), "--save-snapshot", str(tmp_path / "out.json")])
    assert stopped.value.code == 2


@pytest.fixture
def fake_cluster(monkeypatch):
    """read_snapshot and context_namespace without a cluster."""
    read = []

    def fake_read_snapshot(context, run):
        read.append(context)
        return {
            "objects": [{"kind": "Namespace", "metadata": {"name": "hr"}}],
            "read": [],
            "unread": {},
            "served_by_pods": [],
        }

    def fake_context_namespace(context, run):
        return "hr"

    monkeypatch.setattr(cli, "read_snapshot", fake_read_snapshot)
    monkeypatch.setattr(cli, "context_namespace", fake_context_namespace)
    return read


def test_a_context_is_read_and_the_snapshot_saved_with_its_namespace(tmp_path, fake_verifier, fake_cluster):
    saved = tmp_path / "saved.json"
    cli.main(["--context", "kind-kind", "--save-snapshot", str(saved), "kubectl get pods"])
    assert fake_cluster == ["kind-kind"]
    assert fake_verifier.made[0].namespace == "hr"
    assert json.loads(saved.read_text(encoding="utf-8"))["namespace"] == "hr"


def test_a_saved_snapshot_is_never_overwritten(tmp_path, fake_verifier, fake_cluster, capsys):
    saved = tmp_path / "saved.json"
    saved.write_text("kept", encoding="utf-8")
    assert cli.main(["--context", "kind-kind", "--save-snapshot", str(saved), "kubectl get pods"]) == 2
    assert saved.read_text(encoding="utf-8") == "kept"
    assert fake_cluster == []


def test_the_rules_file_is_used_and_its_rules_are_listed(tmp_path, fake_verifier, capsys):
    path = tmp_path / "rules.toml"
    path.write_text('rules_off = ["I5"]', encoding="utf-8")
    cli.main(
        ["--snapshot", snapshot_file(tmp_path), "--rules", str(path), "kubectl scale deploy geo --replicas=3"]
    )
    assert fake_verifier.made[0].rules.rules_off == ["I5"]
    assert "I5 OFF" in capsys.readouterr().err


def test_a_wrong_rules_file_ends_with_exit_code_2(tmp_path, fake_verifier, capsys):
    path = tmp_path / "rules.toml"
    path.write_text("rules_of = []", encoding="utf-8")
    assert cli.main(["--snapshot", snapshot_file(tmp_path), "--rules", str(path)]) == 2
    assert "unknown setting" in capsys.readouterr().err
    assert fake_verifier.made == []
