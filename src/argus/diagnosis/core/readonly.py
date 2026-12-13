"""Read-only guard for the kubectl commands M2 asks to run.

M2 never changes the cluster, and it never sees a Secret's values. Every read it proposes must pass
`is_read_only`, which allows a small set of inspection verbs and rejects shell metacharacters,
watch/follow/edit flags, any flag that would point the command at another cluster or identity, and
any read that could print a Secret's values. The SREGym integration (integrations/sregym/kube.py)
uses the same check, so a read blocked here is blocked in live runs too.

What M2 may still learn about a Secret: that it exists, its type, how many keys it holds, and when
it was made or last changed. `kubectl get secrets` prints NAME, TYPE, DATA (the key count) and AGE;
`-o wide` and `-o name` print no more; `-o jsonpath` and `-o custom-columns` may print metadata
that holds no value, such as `.metadata.managedFields[*].time` (when each change happened).
What it may not run:
  - `get` with any other output: yaml, json, a go-template or `--template`, and any jsonpath or
    custom-columns that reaches the data, the whole object or `.metadata.annotations` (`kubectl
    apply` keeps a full copy of the Secret, data included, in an annotation);
  - `describe` on a Secret: it prints a service-account token's value in full;
  - ways around the check: `--raw` (any API path), `--filename`/`-f` and `-k` (objects named in a
    file or a URL), and `-v` (kubectl's own log prints the API's answers).
Anything named like a Secret is treated as one, so a ConfigMap called `secrets` is blocked too:
rare, and on the safe side.
"""

import re
import shlex

ALLOWED = {
    "get",
    "describe",
    "logs",
    "top",
    "events",
    "explain",
    "api-resources",
    "api-versions",
    "version",
    "cluster-info",
}
ALLOWED_PAIRS = {("auth", "can-i")}
DENY_FLAGS = {
    "-f",
    "--follow",
    "-w",
    "--watch",
    "--watch-only",
    "--edit",
    "--overwrite",
    "-i",
    "-it",
    "-t",
    # Ways around the Secret check: any API path, objects named in a file or a URL, and kubectl's
    # own log, which at -v=8 and above prints the API's answers.
    "--raw",
    "--filename",
    "-k",
    "--kustomize",
    "-v",
    "--v",
    "--vmodule",
}
# The cluster and identity are fixed by the caller (the kube context), never by the LLM.
TARGET_FLAGS = {"--context", "--kubeconfig", "--cluster", "--user", "--server", "-s", "--token", "--as"}
NAMESPACE_FLAGS = {"-n", "--namespace"}
META = ("|", ";", "&", ">", "<", "`", "$(", "\n")

# One-letter flags can be run together: kubectl reads "-Aw" as -A -w and "-fpod.yaml" as -f pod.yaml,
# letter by letter until a letter that takes a value, which takes the rest of the token.
DENY_LETTERS = {"f", "w", "i", "t", "k", "s", "v"}
VALUE_LETTERS = {"o", "n", "l", "L", "c"}

NOT_READ_ONLY = "not read-only"
SHOWS_SECRETS = "it could show Secret values"

SECRET_KINDS = {"secret", "secrets"}
# Output formats that never print a Secret's data: the table (NAME TYPE DATA AGE) and the names.
SECRET_SAFE_FORMATS = {"", "wide", "name"}
# The fields a Secret read may print: metadata that holds no value. Not .metadata as a whole and not
# its annotations (see above). managedFields shows key names and when each change happened, never values.
SAFE_SECRET_FIELD = re.compile(
    r"\.(type|immutable|metadata\.(name|namespace|uid|resourceVersion|generation|creationTimestamp"
    r"|deletionTimestamp|labels|ownerReferences|managedFields)([.\[].*)?)"
)
LIST_ITEMS = re.compile(r"^\.items\[(\*|\d+)\]")  # a path into a list starts .items[*] or .items[0]
JSONPATH_BLOCK = re.compile(r"\{([^{}]*)\}")
QUOTED = re.compile(r'"[^"]*"')  # a text block in a jsonpath template: {"\t"}
# A jsonpath can reach past the fields it names: from the root ($), the current item (@), or by
# searching every level (..).
PATH_ESCAPES = ("$", "@", "..")
# Flags whose value is the next token ("-n secrets"), so that value is never read as a resource.
VALUE_FLAGS = NAMESPACE_FLAGS | {
    "-l",
    "--selector",
    "--field-selector",
    "-o",
    "--output",
    "-L",
    "--label-columns",
    "--sort-by",
    "-c",
    "--container",
    "--template",
}


def is_read_only(cmd: str) -> bool:
    """True when M2 may run `cmd`: a plain read that changes nothing and shows no Secret values."""
    return blocked_reason(cmd) is None


def blocked_reason(cmd: str) -> str | None:
    """Why M2 may not run `cmd` (NOT_READ_ONLY or SHOWS_SECRETS), or None when it may."""
    if any(m in cmd for m in META):
        return NOT_READ_ONLY
    try:
        toks = shlex.split(cmd)
    except ValueError:
        return NOT_READ_ONLY
    if len(toks) < 2 or toks[0] != "kubectl":
        return NOT_READ_ONLY
    args = toks[1:]
    if any(t.split("=", 1)[0] in TARGET_FLAGS | DENY_FLAGS or _denied_letter(t) for t in args):
        return NOT_READ_ONLY
    i = 0
    while i < len(args) and args[i].startswith("-"):  # namespace flag before the verb
        i += 2 if args[i] in NAMESPACE_FLAGS else 1
    if i >= len(args):
        return NOT_READ_ONLY
    verb, rest = args[i], args[i + 1 :]
    if verb == "auth":
        return None if rest and (verb, rest[0]) in ALLOWED_PAIRS else NOT_READ_ONLY
    if verb not in ALLOWED:
        return NOT_READ_ONLY
    if _shows_secret_values(verb, args[:i] + rest):
        return SHOWS_SECRETS
    return None


def _denied_letter(token: str) -> bool:
    """A cluster of one-letter flags ("-Aw", "-fpod.yaml") that holds a denied one."""
    if not token.startswith("-") or token.startswith("--"):
        return False
    for letter in token[1:].split("=", 1)[0]:
        if letter in DENY_LETTERS:
            return True
        if letter in VALUE_LETTERS:
            return False  # the rest of the token is this flag's value
    return False


def _shows_secret_values(verb: str, args: list[str]) -> bool:
    """`args`: every token after `kubectl` except the verb."""
    if verb not in ("get", "describe") or not _names_a_secret(args):
        return False
    if verb == "describe":
        return True  # it prints a service-account token's value in full
    if any(t.split("=", 1)[0] == "--template" for t in args):
        return True  # kubectl prints through a --template, as a go-template or a jsonpath
    output, _, expression = _output(args).partition("=")
    output = output.lower()
    if output in SECRET_SAFE_FORMATS:
        return False
    if output in ("jsonpath", "jsonpath-as-json"):
        return not _metadata_only_jsonpath(expression)
    if output == "custom-columns":
        return not _metadata_only_columns(expression)
    return True  # yaml, json, a go-template, a template file, or any format added later


def _names_a_secret(args: list[str]) -> bool:
    """A resource token names Secrets: secret, secrets, secret/NAME, pods,secrets, secrets.v1."""
    value_next = False
    for token in args:
        if value_next:
            value_next = False
            continue
        if token.startswith("-"):
            value_next = token in VALUE_FLAGS
            continue
        for part in token.split(","):
            if part.split("/", 1)[0].split(".", 1)[0].lower() in SECRET_KINDS:
                return True
    return False


def _output(args: list[str]) -> str:
    """The -o/--output value, e.g. "jsonpath={.metadata.name}"; "" when there is none.
    The last one wins, as in kubectl."""
    value = ""
    for i, token in enumerate(args):
        if token in ("-o", "--output"):
            value = args[i + 1] if i + 1 < len(args) else ""
        elif token.startswith("--output="):
            value = token.removeprefix("--output=")
        elif token.startswith("-o"):
            value = token[2:].removeprefix("=")
    return value


def _metadata_only_jsonpath(template: str) -> bool:
    """A jsonpath template that prints only safe metadata and plain text, e.g.
    {range .items[*]}{.metadata.name}{"\\t"}{.metadata.managedFields[*].time}{"\\n"}{end}."""
    if any(escape in template for escape in PATH_ESCAPES):
        return False
    outside = JSONPATH_BLOCK.sub("", template)
    if "{" in outside or "}" in outside:
        return False  # braces this parser can't pair, so it can't tell what kubectl would print
    for block in (b.strip() for b in JSONPATH_BLOCK.findall(template)):
        if block == "end" or QUOTED.fullmatch(block):
            continue
        if block.startswith("range "):
            if block.removeprefix("range ").strip() not in (".items", ".items[*]"):
                return False
            continue
        if not SAFE_SECRET_FIELD.fullmatch(LIST_ITEMS.sub("", block)):
            return False
    return True


def _metadata_only_columns(spec: str) -> bool:
    """A custom-columns spec whose every column prints safe metadata, e.g.
    NAME:.metadata.name,CHANGED:.metadata.managedFields[*].time."""
    if not spec or any(escape in spec for escape in PATH_ESCAPES):
        return False
    for column in spec.split(","):
        _, colon, path = column.partition(":")
        path = path.strip().removeprefix("{").removesuffix("}").strip()
        if not colon or not SAFE_SECRET_FIELD.fullmatch(path if path.startswith(".") else "." + path):
            return False
    return True
