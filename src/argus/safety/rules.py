"""M3's rules, in one place: the built-in ones, and the user's rules file.

    load_rules(path) -> Rules        no path: every built-in rule on, nothing added

The built-in rules are in built_in_rules.toml. The user's rules file is TOML too. Every setting is optional:

    protected_namespaces = ["payments"]     # added to Kubernetes' own namespaces
    rules_off = ["I5"]                      # built-in rules this cluster doesn't want
    policies = "policies"                   # a folder next to this file: the user's own rules

    [minimum_pods]                          # must come last: TOML puts the lines below in this table
    "hotel-reservation/frontend" = 2        # namespace/workload = pods it must keep

The policies folder holds the user's own rules, in two formats:
    .toml                 M3's format, the same as built_in_rules.toml: conditions on M3's facts, which
                          count over several objects. Z3 checks them.
    .yaml, .yml, .json    Kubernetes ValidatingAdmissionPolicy: conditions on any field of one object.
                          M3's copy of the cluster checks them (effects/user_rules.py).

A mistake in the file is an error, never a rule that is silently left out. Keep the file where the
agent can't write: whoever edits it decides what M3 allows.
"""

import os
import tomllib
from dataclasses import dataclass, field
from typing import Any

from argus.safety.condition import ConditionError, read_condition
from argus.safety.solver.facts import FACTS

# M3's built-in rules, in the same format as a user's own.
BUILT_IN_FILE = os.path.join(os.path.dirname(__file__), "built_in_rules.toml")
RULE_FIELDS = ["about", "for_each", "must_hold", "already_broken"]

# Kubernetes creates these for its own components (kubernetes.io docs, "Namespaces"). "default" is
# also created by Kubernetes, but it is meant for user workloads, so it is not protected.
KUBERNETES_NAMESPACES = ["kube-system", "kube-public", "kube-node-lease"]

SETTINGS = ["protected_namespaces", "rules_off", "minimum_pods", "policies"]
POLICY_FILES = (".toml", ".yaml", ".yml", ".json")
MOST_PODS = 2**31 - 1  # Kubernetes stores replica counts as 32-bit integers


class RulesError(Exception):
    """The rules file is wrong or can't be read. M3 then checks nothing and blocks (fail-closed)."""


def built_in_rules() -> dict[str, dict[str, Any]]:
    """I1 to I5, from built_in_rules.toml."""
    try:
        with open(BUILT_IN_FILE, encoding="utf-8") as f:
            text = f.read()
    except OSError as error:
        raise RulesError("the built-in rules are missing: " + str(error)) from error
    return read_rules(text, "built_in_rules.toml")


def read_rules(text: str, file: str) -> dict[str, dict[str, Any]]:
    """The rules in one TOML file: {name: rule}. Each condition is read into a tree (condition.py)."""
    try:
        data = tomllib.loads(text)
    except ValueError as error:
        raise RulesError("could not read " + file + ": " + str(error)) from error
    rules = {}
    for name, table in data.items():
        if name == "" or " " in name:
            raise RulesError(file + ": a rule's name can't be empty or have spaces: '" + name + "'")
        rules[name] = read_rule(table, file + ": " + name)
    return rules


def read_rule(table: Any, where: str) -> dict[str, Any]:
    """Check one rule's fields and read its conditions."""
    if not isinstance(table, dict):
        raise RulesError(where + " is not a rule: write it as [name] with the fields below it")
    for field_name in table:
        if field_name not in RULE_FIELDS:
            raise RulesError(where + ": unknown field " + field_name)
    for field_name in RULE_FIELDS:
        if field_name == "already_broken" and field_name not in table:
            continue
        if not isinstance(table.get(field_name), str):
            raise RulesError(where + ": " + field_name + " is missing or is not a text")
    if table["for_each"] not in FACTS:
        raise RulesError(where + ": for_each must be one of: " + ", ".join(FACTS))

    facts = [fact.__name__ for fact in FACTS[table["for_each"]]]
    rule = {"about": table["about"], "for_each": table["for_each"], "already_broken": None}
    try:
        rule["must_hold"] = read_condition(table["must_hold"], facts)
        if "already_broken" in table:
            rule["already_broken"] = read_condition(table["already_broken"], facts)
    except ConditionError as error:
        raise RulesError(where + ": " + str(error)) from error
    return rule


@dataclass
class Rules:
    """The rules one Verifier checks with."""

    checks: dict[str, dict[str, Any]] = field(default_factory=built_in_rules)  # name -> rule, for Z3
    protected_namespaces: list[str] = field(default_factory=lambda: list(KUBERNETES_NAMESPACES))
    rules_off: list[str] = field(default_factory=list)
    minimum_pods: dict[str, int] = field(default_factory=dict)  # "namespace/workload" -> pods
    policies: dict[str, str] = field(default_factory=dict)  # Kubernetes policy file name -> its text

    def in_use(self) -> list[dict[str, Any]]:
        """The rules Z3 checks: all but the ones that are switched off."""
        rules = []
        for name, rule in self.checks.items():
            if name not in self.rules_off:
                rules.append({"name": name, **rule})
        return rules


def load_rules(path: str) -> Rules:
    """Read the rules file. An empty path gives the built-in rules only. Raises RulesError."""
    if path == "":
        return Rules()
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except (OSError, ValueError) as error:
        raise RulesError("could not read " + path + ": " + str(error)) from error

    for name in data:
        if name not in SETTINGS:
            raise RulesError("unknown setting " + name + "; the settings are " + ", ".join(SETTINGS))
    rules = Rules()
    rules.protected_namespaces.extend(names(data, "protected_namespaces"))
    rules.rules_off = names(data, "rules_off")
    for name in rules.rules_off:
        if name not in rules.checks:
            raise RulesError("rules_off: there is no built-in rule " + name)
    rules.minimum_pods = minimums(data.get("minimum_pods", {}))
    if "policies" in data:
        for name, text in policy_files(path, data["policies"]).items():
            if name.endswith(".toml"):
                add_own_rules(rules, name, text)
            else:
                rules.policies[name] = text
    return rules


def add_own_rules(rules: Rules, file: str, text: str) -> None:
    """Add the user's rules of one .toml file. A name can be used once."""
    own = read_rules(text, file)
    if not own:
        raise RulesError(file + " has no rule")
    for name, rule in own.items():
        if name in rules.checks:
            raise RulesError(file + ": there is already a rule " + name)
        rules.checks[name] = rule


def names(data: dict[str, Any], setting: str) -> list[str]:
    """A setting that is a list of names."""
    value = data.get(setting, [])
    if not isinstance(value, list):
        raise RulesError(setting + " must be a list of names")
    for name in value:
        if not isinstance(name, str) or name == "":
            raise RulesError(setting + " must be a list of names")
    return value


def minimums(table: Any) -> dict[str, int]:
    """minimum_pods: "namespace/workload" -> the pods it must keep."""
    if not isinstance(table, dict):
        raise RulesError("minimum_pods must be a table: [minimum_pods]")
    for key, value in table.items():
        namespace, _, workload = key.partition("/")
        if namespace == "" or workload == "" or "/" in workload:
            raise RulesError("minimum_pods: " + key + " must be written as namespace/workload")
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MOST_PODS:
            raise RulesError("minimum_pods: " + key + " must be a whole number, 0 or more")
    return table


def policy_files(path: str, folder: Any) -> dict[str, str]:
    """The text of each policy file in `folder`, which is next to the rules file."""
    if not isinstance(folder, str) or folder == "":
        raise RulesError("policies must be the name of a folder")
    folder = os.path.join(os.path.dirname(path), folder)
    texts = {}
    try:
        for name in sorted(os.listdir(folder)):
            if name.endswith(POLICY_FILES):
                with open(os.path.join(folder, name), encoding="utf-8") as f:
                    texts[name] = f.read()
    except (OSError, ValueError) as error:
        raise RulesError("policies: could not read " + folder + ": " + str(error)) from error
    if not texts:
        raise RulesError("policies: " + folder + " has no .toml, .yaml, .yml or .json file")
    return texts


def describe(rules: Rules, objects: list[dict[str, Any]]) -> list[str]:
    """Every rule in use, one line each. `objects`: the snapshot's, to point out a mistyped name."""
    lines = []
    for name, rule in rules.checks.items():
        state = "on "
        if name in rules.rules_off:
            state = "OFF"
        lines.append(name + " " + state + " " + rule["about"])
    lines.append("protected namespaces: " + ", ".join(rules.protected_namespaces))
    known = []
    for obj in objects:
        known.append(obj["metadata"].get("namespace", "") + "/" + obj["metadata"]["name"])
    for key, pods in rules.minimum_pods.items():
        line = "minimum pods, " + key + ": at least " + str(pods)
        if key not in known:
            line = line + " (no such object in the snapshot)"
        lines.append(line)
    for name in rules.policies:
        lines.append("the user's own Kubernetes policy: " + name)
    return lines
