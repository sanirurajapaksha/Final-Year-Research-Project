"""Balanced scoring (ARGUS_M2_BALANCED_SCORING): the checks that stop one read from counting too much.

The controller uses three small pieces when the switch is on:
  - read_place: which place a read looks at, so a second read of the same place counts less (damping);
  - quoted: whether the quote the LLM gives for a verdict is really in the read's output;
  - shuffled: the hypotheses in a fixed but mixed order, so the LLM can't favour whichever comes first.
"""

import random
import re

# kubectl verbs that read something, and the flags whose value is the next word (so it isn't a kind).
VERBS = {"get", "describe", "logs", "top", "events", "explain"}
VALUE_FLAGS = {
    "-n",
    "--namespace",
    "-l",
    "--selector",
    "-o",
    "--output",
    "-c",
    "--container",
    "--tail",
    "--since",
    "--field-selector",
    "--context",
    "--sort-by",
    "-L",
    "--label-columns",
}
# Short and plural kind names that dropping a final "s" doesn't turn into the singular.
KINDS = {
    "po": "pod",
    "deploy": "deployment",
    "svc": "service",
    "ep": "endpoint",
    "ev": "event",
    "no": "node",
    "ns": "namespace",
    "sts": "statefulset",
    "ds": "daemonset",
    "rs": "replicaset",
    "cm": "configmap",
    "pvc": "persistentvolumeclaim",
    "pv": "persistentvolume",
    "sc": "storageclass",
    "storageclasses": "storageclass",
    "netpol": "networkpolicy",
    "networkpolicies": "networkpolicy",
    "ing": "ingress",
    "ingresses": "ingress",
    "hpa": "horizontalpodautoscaler",
}
QUOTE_MIN = 4  # characters, spaces left out: a shorter quote ("ok", "0") appears in almost any output
ELLIPSIS = re.compile(r"\.\.\.|…")
SPACE = re.compile(r"\s+")


def read_place(component: str, command: str) -> tuple[str, str, str]:
    """(component, verb, kind) for a kubectl read, e.g. ("geo", "describe", "pod").

    Two reads with the same place show the same thing from the same source, so the second one is weak
    new evidence: `describe pods -l app=geo` and `describe pod geo-7c9` are one place. All logs of a
    component are one place ("logs", ""). A read that isn't kubectl, or whose verb isn't one of VERBS
    (`kubectl auth can-i get pods` shows a permission, not pods), is its own place: (component, "other",
    the whole command).
    """
    words = command.split()
    own_place = component, "other", " ".join(words)
    if not words or words[0] != "kubectl":
        return own_place
    verb, kind, skip = "", "", False
    for word in words[1:]:
        if skip:
            skip = False
        elif word.startswith("-"):
            skip = word in VALUE_FLAGS  # "-n demo": demo is the flag's value, not a kind
        elif not verb:
            verb = word
            if verb not in VERBS:
                return own_place
        else:
            kind = _kind(word)
            break
    if not verb:
        return own_place
    if verb == "logs":
        kind = ""  # current and previous logs of one component are one source
    return component, verb, kind


def _kind(word: str) -> str:
    name = word.split("/")[0].lower()  # deployment/geo -> deployment
    return KINDS.get(name, name.removesuffix("s"))


def quoted(quote: str, text: str) -> bool:
    """True when the quote is really in `text`: every part of it (split at "...") appears, in order.

    Spaces, line breaks and letter case don't count, so a quote copied from indented JSON still matches.
    A quote shorter than QUOTE_MIN characters never counts: it would match almost anything.
    """
    parts = [p for p in (_flat(part) for part in ELLIPSIS.split(quote)) if p]
    if sum(len(p) for p in parts) < QUOTE_MIN:
        return False
    haystack, at = _flat(text), 0
    for part in parts:
        found = haystack.find(part, at)
        if found < 0:
            return False
        at = found + len(part)
    return True


def _flat(text: str) -> str:
    """Lower case without any whitespace, and without quote marks or backticks at the ends."""
    return SPACE.sub("", text).strip("`'\"").lower()


def shuffled(items: dict[str, str], seed: str) -> dict[str, str]:
    """The same items in an order mixed by `seed`: the same seed always gives the same order."""
    keys = list(items)
    random.Random(seed).shuffle(keys)
    return {k: items[k] for k in keys}
