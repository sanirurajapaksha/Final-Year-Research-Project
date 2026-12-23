"""rules.py and condition.py: the built-in rules, the user's rules file and the user's own rules."""

from pathlib import Path

import pytest

from argus.safety import rules as rules_module
from argus.safety.condition import ConditionError, read_condition
from argus.safety.rules import (
    KUBERNETES_NAMESPACES,
    Rules,
    RulesError,
    built_in_rules,
    describe,
    load_rules,
    read_rules,
)
from argus.safety.solver.facts import FACTS

FULL = """
protected_namespaces = ["payments"]
rules_off = ["I5"]
policies = "policies"

[minimum_pods]
"hr/frontend" = 2
"""


def rules_file(tmp_path, text):
    path = tmp_path / "rules.toml"
    path.write_text(text, encoding="utf-8")
    return str(path)


OWN = """
[three-pods]
about = "every workload keeps at least 3 pods"
for_each = "workload"
must_hold = "replicas_after >= 3 or replicas_after >= replicas_before"
"""


def folder_with(tmp_path, name, text):
    """A rules file whose policies folder has one file."""
    (tmp_path / "policies").mkdir()
    (tmp_path / "policies" / name).write_text(text, encoding="utf-8")
    return rules_file(tmp_path, 'policies = "policies"')


def test_the_built_in_rules_are_read_from_their_file():
    rules = built_in_rules()
    assert list(rules) == ["I1", "I2", "I3", "I4", "I5"]
    assert rules["I2"]["must_hold"] == ["not", "in_protected_namespace"]
    assert rules["I2"]["already_broken"] is None
    assert rules["I5"]["already_broken"] == ["==", "selected_ready_before", 0]


def test_without_the_built_in_file_nothing_is_checked(monkeypatch):
    # M3 must not run with no rules: every command would then be approved.
    monkeypatch.setattr(rules_module, "BUILT_IN_FILE", "nowhere.toml")
    with pytest.raises(RulesError, match="built-in rules are missing"):
        load_rules("")


def test_without_a_file_every_built_in_rule_is_on():
    rules = load_rules("")
    assert [rule["name"] for rule in rules.in_use()] == ["I1", "I2", "I3", "I4", "I5"]
    assert rules == Rules()
    assert rules.protected_namespaces == ["kube-system", "kube-public", "kube-node-lease"]
    assert rules.rules_off == []
    assert rules.minimum_pods == {}
    assert rules.policies == {}


def test_a_full_file(tmp_path):
    (tmp_path / "policies").mkdir()
    (tmp_path / "policies" / "b.yaml").write_text("kind: B", encoding="utf-8")
    (tmp_path / "policies" / "a.json").write_text("{}", encoding="utf-8")
    (tmp_path / "policies" / "notes.txt").write_text("not a rule", encoding="utf-8")
    rules = load_rules(rules_file(tmp_path, FULL))
    # Kubernetes' own namespaces stay protected: a file can't drop them by accident.
    assert rules.protected_namespaces == KUBERNETES_NAMESPACES + ["payments"]
    assert rules.rules_off == ["I5"]
    assert rules.minimum_pods == {"hr/frontend": 2}
    assert rules.policies == {"a.json": "{}", "b.yaml": "kind: B"}


def test_two_loads_of_the_same_file_are_equal_until_a_policy_changes(tmp_path):
    (tmp_path / "policies").mkdir()
    (tmp_path / "policies" / "a.yaml").write_text("one", encoding="utf-8")
    path = rules_file(tmp_path, FULL)
    first = load_rules(path)
    assert load_rules(path) == first
    (tmp_path / "policies" / "a.yaml").write_text("two", encoding="utf-8")
    assert load_rules(path) != first


@pytest.mark.parametrize(
    ("text", "reason_part"),
    [
        ("protected_namespace = []", "unknown setting"),
        ('protected_namespaces = "payments"', "must be a list of names"),
        ("protected_namespaces = [1]", "must be a list of names"),
        ('rules_off = ["I9"]', "no built-in rule I9"),
        ("minimum_pods = 2", "must be a table"),
        ('[minimum_pods]\n"frontend" = 2', "namespace/workload"),
        ('[minimum_pods]\n"hr/frontend" = -1', "whole number"),
        ('[minimum_pods]\n"hr/frontend" = true', "whole number"),
        ('[minimum_pods]\n"hr/frontend" = 3000000000', "whole number"),
        ("policies = 3", "must be the name of a folder"),
        ('policies = "nowhere"', "could not read"),
        ("not toml", "could not read"),
    ],
)
def test_a_wrong_file_is_an_error(tmp_path, text, reason_part):
    with pytest.raises(RulesError, match=reason_part):
        load_rules(rules_file(tmp_path, text))


def test_a_missing_file_is_an_error(tmp_path):
    with pytest.raises(RulesError, match="could not read"):
        load_rules(str(tmp_path / "nope.toml"))


def test_a_policies_folder_without_a_policy_is_an_error(tmp_path):
    (tmp_path / "policies").mkdir()
    with pytest.raises(RulesError, match="has no .toml"):
        load_rules(rules_file(tmp_path, 'policies = "policies"'))


# ---- the user's own rules in M3's format ----


def test_a_users_own_rule_is_added_to_the_built_in_ones(tmp_path):
    rules = load_rules(folder_with(tmp_path, "ours.toml", OWN))
    assert list(rules.checks) == ["I1", "I2", "I3", "I4", "I5", "three-pods"]
    own = rules.in_use()[-1]
    assert own["name"] == "three-pods"
    assert own["for_each"] == "workload"
    two_ways = [[">=", "replicas_after", 3], [">=", "replicas_after", "replicas_before"]]
    assert own["must_hold"] == ["or"] + two_ways
    assert rules.policies == {}  # nothing for the copy to check


@pytest.mark.parametrize(
    ("old", "new", "reason_part"),
    [
        ("three-pods", "I1", "ours.toml: there is already a rule I1"),
        ("three-pods", '"three pods"', "can't be empty or have spaces"),
        ("replicas_after >= 3", "replicas >= 3", "three-pods: unknown fact replicas; the facts here are"),
        ("replicas_after >= 3", "ready_during", "ready_during is a number"),
        ('"workload"', '"pod"', "for_each must be one of: changed object, deleted object, workload"),
        ("must_hold", "must_holds", "unknown field must_holds"),
        ("about =", "# about =", "about is missing or is not a text"),
        ("[three-pods]", "", "about is not a rule"),
        ("[three-pods]", "[three-pods", "could not read ours.toml"),
    ],
)
def test_a_wrong_own_rule_is_an_error(tmp_path, old, new, reason_part):
    path = folder_with(tmp_path, "ours.toml", OWN.replace(old, new, 1))
    with pytest.raises(RulesError, match=reason_part):
        load_rules(path)


def test_a_rule_file_without_a_rule_is_an_error(tmp_path):
    with pytest.raises(RulesError, match="ours.toml has no rule"):
        load_rules(folder_with(tmp_path, "ours.toml", "# nothing yet"))


def test_already_broken_is_checked_too():
    with pytest.raises(RulesError, match="unknown fact nope"):
        read_rules(OWN + 'already_broken = "nope < 3"', "ours.toml")


NAMES = ["replicas_after", "minimum", "in_protected_namespace"]


def test_a_condition_becomes_a_tree():
    text = "not in_protected_namespace and (replicas_after >= minimum or replicas_after > 5)"
    tree = ["or", [">=", "replicas_after", "minimum"], [">", "replicas_after", 5]]
    assert read_condition(text, NAMES) == ["and", ["not", "in_protected_namespace"], tree]
    chain = ["and", ["<=", 0, "replicas_after"], ["<", "replicas_after", 5]]
    assert read_condition("0 <= replicas_after\n < 5", NAMES) == chain


@pytest.mark.parametrize(
    "text",
    [
        "",
        "minimum >=",
        "minimum = 1",
        "minimum >= 1 && replicas_after >= 1",
        "minimum",
        "1",
        "True",
        "1 >= 0",
        "minimum >= 1.5",
        "minimum >= -1",
        "minimum >= True",
        "minimum >= '1'",
        "minimum + 1 >= 2",
        "minimum in [1, 2]",
        "in_protected_namespace >= 1",
        "minimum >= 1, replicas_after >= 1",
        "minimum) or (minimum",
        "__import__('os').system('echo hi')",
        "minimum.real >= 1",
        "minimum >= 1 if minimum >= 1 else minimum >= 2",
    ],
)
def test_anything_else_in_a_condition_is_an_error(text):
    with pytest.raises(ConditionError):
        read_condition(text, NAMES)


# ---- the help page (README.md) says what the code does ----

README = (Path(rules_module.__file__).parent / "README.md").read_text(encoding="utf-8")


def readme_facts():
    """The fact tables of the README: {for_each: its lines}."""
    tables = {}
    for part in README.split("\n#### for_each = ")[1:]:
        title, rest = part.split("\n", 1)
        rows = []
        for line in rest.split("\n#")[0].split("\n"):
            if line.startswith("| `"):
                rows.append(line)
        tables[title.strip('"')] = rows
    return tables


def test_the_readme_lists_every_fact_with_its_meaning():
    expected = {}
    for for_each, functions in FACTS.items():
        expected[for_each] = []
        for fact in functions:
            expected[for_each].append("| `" + fact.__name__ + "` | " + fact.__doc__ + " |")
    assert readme_facts() == expected


def test_the_example_rules_in_the_readme_can_be_read():
    examples = []
    for block in README.split("```toml\n")[1:]:
        text = block.split("```")[0]
        if "must_hold" in text:
            examples.extend(read_rules(text, "README.md"))
    assert "three-pods" in examples


def test_describe_lists_every_rule_in_one_place():
    rules = Rules(rules_off=["I5"], minimum_pods={"hr/geo": 2, "hr/typo": 1}, policies={"a.yaml": ""})
    rules.checks.update(read_rules(OWN, "ours.toml"))
    geo = {"kind": "Deployment", "metadata": {"name": "geo", "namespace": "hr"}}
    text = "\n".join(describe(rules, [geo]))
    for name in ["I1", "I2", "I3"]:
        assert name + " on" in text
    assert "I5 OFF" in text
    assert "I4 on" in text
    assert "hr/geo: at least 2" in text
    assert "hr/typo: at least 1 (no such object in the snapshot)" in text
    assert "a.yaml" in text
    assert "three-pods on  every workload keeps at least 3 pods" in text
