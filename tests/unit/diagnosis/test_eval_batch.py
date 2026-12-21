import json

import pytest

from argus.diagnosis.eval import batch
from argus.diagnosis.eval.batch import BatchError, check_problems, command, parse_switches, parser, run_batch

SPLIT = {"dev_a": "dev", "dev_b": "dev", "held_a": "held_out", "held_b": "held_out"}


@pytest.fixture(autouse=True)
def fake_git(monkeypatch):
    """Each folder's commit, without running git: the real call is tested once, below."""
    answers = {("rev-parse", "HEAD"): "abc123", ("status", "--porcelain", "--untracked-files=no"): ""}
    monkeypatch.setattr(batch, "_git", lambda folder, *args: answers[args])


@pytest.fixture
def setup(tmp_path):
    split = tmp_path / "split.json"
    split.write_text(json.dumps({"dev": ["dev_a", "dev_b"], "held_out": ["held_a", "held_b"]}))
    sregym = tmp_path / "sregym"
    (sregym / "results" / "old_run").mkdir(parents=True)  # an earlier run: never claimed by this batch
    return tmp_path, split, sregym


def args(tmp_path, split, sregym, *more):
    base = ["--name", "try", "--sregym", str(sregym), "--split", str(split), "--out", str(tmp_path / "exp")]
    return parser().parse_args([*base, *more])


class FakeSREGym:
    """Stands in for `uv run main.py`: makes `folders` new results folders per run, as SREGym does."""

    def __init__(self, sregym, folders=1, code=0, manifest=None):
        self.sregym, self.folders, self.code, self.manifest = sregym, folders, code, manifest
        self.calls = []

    def __call__(self, cmd, cwd, env):
        if self.manifest is not None:  # what the record said when this problem started
            self.calls.append(json.loads(self.manifest.read_text()) if self.manifest.exists() else None)
        else:
            self.calls.append((cmd, cwd, env))
        problem = cmd[cmd.index("--problem") + 1]
        for i in range(self.folders):
            (self.sregym / "results" / f"{problem}_{i}").mkdir()
        return self.code


def test_held_out_problems_need_the_flag_and_a_batch_of_their_own():
    check_problems(["dev_a", "dev_b"], SPLIT, held_out=False)
    check_problems(["held_a"], SPLIT, held_out=True)
    with pytest.raises(BatchError, match="need --held-out.*held_a"):
        check_problems(["dev_a", "held_a"], SPLIT, held_out=False)
    with pytest.raises(BatchError, match="dev problems: dev_a"):
        check_problems(["held_a", "dev_a"], SPLIT, held_out=True)


def test_a_problem_outside_the_split_a_repeat_or_none_at_all_is_refused():
    with pytest.raises(BatchError, match="split is unknown: brand_new"):
        check_problems(["dev_a", "brand_new"], SPLIT, held_out=False)
    with pytest.raises(BatchError, match="twice"):
        check_problems(["dev_a", "dev_a"], SPLIT, held_out=False)
    with pytest.raises(BatchError, match="no problems"):
        check_problems([], SPLIT, held_out=False)


def test_switches_are_argus_names_and_never_secrets():
    assert parse_switches(["ARGUS_M2_SWEEP=on", "ARGUS_M2_PRESET=A3"]) == {
        "ARGUS_M2_SWEEP": "on",
        "ARGUS_M2_PRESET": "A3",
    }
    for bad in ("PATH=/x", "ARGUS_M2_SWEEP", "argus_m2_sweep=on"):
        with pytest.raises(BatchError, match="ARGUS_NAME=value"):
            parse_switches([bad])
    with pytest.raises(BatchError, match="secret"):
        parse_switches(["ARGUS_LLM_API_KEY=abc"])


def test_the_command_is_the_documented_one_plus_only_what_was_asked(setup):
    plain = args(*setup)
    assert command("dev_a", plain) == [
        "uv",
        "run",
        "main.py",
        "--agent",
        "argus",
        "--problem",
        "dev_a",
        "--internet-access",
        "open",
    ]
    full = args(
        *setup, "--stages", "mitigation", "--model", "m", "--judge-model", "j", "--attempts", "3", "--noise"
    )
    assert command("dev_a", full)[9:] == [
        "--stages",
        "mitigation",
        "--model",
        "m",
        "--judge-model",
        "j",
        "--n-attempts",
        "3",
        "--noise",
    ]


def test_a_batch_runs_each_problem_and_records_where_its_results_went(setup):
    tmp_path, split, sregym = setup
    fake = FakeSREGym(sregym)
    environ = {"ARGUS_M2_EIG": "on", "ARGUS_LLM_API_KEY": "sk-x", "ARGUS_M2_FAKE_TOKEN": "t", "HOME": "/h"}
    a = args(*setup, "--problems", "dev_a", "dev_b", "--switch", "ARGUS_M2_SWEEP=on")
    folder = run_batch(a, runner=fake, environ=environ)
    manifest = json.loads((folder / "manifest.json").read_text())
    assert [r["problem"] for r in manifest["runs"]] == ["dev_a", "dev_b"]
    assert [r["results_dir"] for r in manifest["runs"]] == [
        str((sregym / "results" / "dev_a_0").resolve()),
        str((sregym / "results" / "dev_b_0").resolve()),
    ]
    assert manifest["switches"] == {"ARGUS_M2_EIG": "on", "ARGUS_M2_SWEEP": "on"}  # no key, no token, no HOME
    assert manifest["split"] == "dev" and manifest["problems"] == ["dev_a", "dev_b"]
    assert (manifest["argus_commit"], manifest["sregym_commit"]) == ("abc123", "abc123")
    assert manifest["argus_uncommitted_changes"] is False
    assert "sk-x" not in (folder / "manifest.json").read_text()
    cmd, cwd, env = fake.calls[0]
    assert cwd == sregym and env["ARGUS_M2_SWEEP"] == "on" and env["ARGUS_LLM_API_KEY"] == "sk-x"
    assert env["SREGYM_AGENT_REGISTRY"].endswith("agents.yaml") and "ARGUS_PYTHON" in env
    assert (folder / "NOTES.md").exists()


def test_the_record_is_kept_after_every_problem(setup):
    tmp_path, split, sregym = setup
    fake = FakeSREGym(sregym, manifest=tmp_path / "exp" / "manifest.json")
    run_batch(args(*setup, "--problems", "dev_a", "dev_b"), runner=fake, environ={})
    assert fake.calls[0] is None  # nothing had run yet
    assert [r["problem"] for r in fake.calls[1]["runs"]] == ["dev_a"]


def test_a_run_that_made_no_folder_or_two_is_left_for_a_person_to_check(setup):
    tmp_path, split, sregym = setup
    run_batch(args(*setup, "--problems", "dev_a"), runner=FakeSREGym(sregym, folders=2, code=3), environ={})
    (run,) = json.loads((tmp_path / "exp" / "manifest.json").read_text())["runs"]
    assert run["results_dir"] is None and len(run["results_dirs_seen"]) == 2 and run["exit_code"] == 3


def test_a_batchs_record_is_never_overwritten(setup):
    tmp_path, split, sregym = setup
    run_batch(args(*setup, "--problems", "dev_a"), runner=FakeSREGym(sregym), environ={})
    with pytest.raises(BatchError, match="never overwritten"):
        run_batch(args(*setup, "--problems", "dev_b"), runner=FakeSREGym(sregym), environ={})


def test_held_out_problems_are_refused_before_anything_runs(setup):
    tmp_path, split, sregym = setup
    fake = FakeSREGym(sregym)
    with pytest.raises(BatchError):
        run_batch(args(*setup, "--problems", "dev_a", "held_a"), runner=fake, environ={})
    assert fake.calls == [] and not (tmp_path / "exp").exists()
    folder = run_batch(args(*setup, "--problems", "held_a", "--held-out"), runner=fake, environ={})
    assert json.loads((folder / "manifest.json").read_text())["split"] == "held_out"


def test_a_dry_run_prints_and_runs_nothing(setup, capsys):
    tmp_path, split, sregym = setup
    fake = FakeSREGym(sregym)
    run_batch(args(*setup, "--problems", "dev_a", "--dry-run"), runner=fake, environ={})
    assert fake.calls == [] and not (tmp_path / "exp").exists()
    assert "--problem dev_a" in capsys.readouterr().out


def test_the_command_line_refuses_with_a_reason(setup, capsys, monkeypatch):
    tmp_path, split, sregym = setup
    base = ["--sregym", str(sregym), "--split", str(split), "--out", str(tmp_path / "exp")]
    assert batch.main(["--name", "Bad Name", *base, "--problems", "dev_a"]) == 2
    assert batch.main(["--name", "ok", *base, "--problems", "held_a"]) == 2
    assert "refused:" in capsys.readouterr().err
    monkeypatch.setattr(batch, "_run", FakeSREGym(sregym))
    assert batch.main(["--name", "ok", *base, "--problems", "dev_a"]) == 0
    assert "manifest.json" in capsys.readouterr().out


def test_a_record_says_so_when_git_could_not_tell(setup, monkeypatch):
    tmp_path, split, sregym = setup
    monkeypatch.setattr(batch, "_git", lambda folder, *args: None)
    folder = run_batch(args(*setup, "--problems", "dev_a"), runner=FakeSREGym(sregym), environ={})
    manifest = json.loads((folder / "manifest.json").read_text())
    assert (manifest["argus_commit"], manifest["argus_uncommitted_changes"]) == (None, None)


def test_uncommitted_changes_are_recorded(setup, monkeypatch):
    tmp_path, split, sregym = setup
    monkeypatch.setattr(batch, "_git", lambda folder, *args: " M src/x.py" if "status" in args else "abc")
    folder = run_batch(args(*setup, "--problems", "dev_a"), runner=FakeSREGym(sregym), environ={})
    assert json.loads((folder / "manifest.json").read_text())["argus_uncommitted_changes"] is True


def test_git_outside_a_repository_gives_no_commit(tmp_path, monkeypatch):
    monkeypatch.undo()  # the real _git
    assert batch._git(tmp_path, "rev-parse", "HEAD") is None
    assert batch._git(tmp_path / "missing", "rev-parse", "HEAD") is None
