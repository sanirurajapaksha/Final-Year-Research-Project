"""Step 0: syntactic pre-filter (no LLM).

Rejects command shapes M3 can't reason about, before any parsing or solving:
- anything that isn't a single `kubectl` command;
- shell operators outside quotes: pipes, compound commands (&&, ||, ;), background (&),
  redirection (<, >), subshells;
- command substitution (`...` or $(...)), shell variables ($) and the comment character (#),
  except inside single quotes, where a shell reads them as plain text;
- multi-line input, anywhere in the string;
- interactive or stdin forms (-i, -t, --stdin, --tty, -f -);
- subcommands whose effect can't be checked: debug, attach, exec;
- subcommands blocked by policy: port-forward, proxy. They change no cluster object, but they run
  until stopped and open network access to the cluster. Also config: it changes kubectl's own
  settings, such as which cluster later commands reach, which M3 can't check.

edit, cp and wait go on to the parser: edit is an unknown change to one object, cp out of a pod
and wait change nothing (plans/M3_flow.md §3.2). The parser blocks cp into a pod.

Starting rule list: Stratus App. A, Table 5. Rejecting is always the safe direction: a command
rejected here is blocked, never executed.
"""

import shlex

SHELL_OPERATOR_CHARS = set("();<>|&")

UNCHECKABLE_SUBCOMMANDS = {"debug", "attach", "exec"}

POLICY_BLOCKED_SUBCOMMANDS = {"port-forward", "proxy"}

SETTINGS_SUBCOMMANDS = {"config"}

INTERACTIVE_FLAGS = {"-i", "-t", "-it", "-ti", "--stdin", "--tty"}

# Global kubectl flags that take a separate value, so the value isn't mistaken for the subcommand.
FLAGS_WITH_VALUE = {"-n", "--namespace", "--context", "--kubeconfig", "--cluster", "--user", "-s", "--server"}


def tokenize(command: str) -> list[str]:
    """Split like a POSIX shell, keeping shell operators as separate tokens.

    Raises ValueError on unbalanced quotes.
    """
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    # shlex treats '#' as a comment by default and drops the rest of the line.
    # Turn that off, so M3 sees every character of the command (same as shlex.split).
    lexer.commenters = ""
    return list(lexer)


def outside_single_quotes(command: str) -> str:
    """The command without the text inside single quotes. A shell changes nothing in that text, so a $
    there is only a $. Inside double quotes a $ still counts, and a ' there is a normal character."""
    kept = ""
    quote = ""  # the quote we are inside: ', " or none
    escaped = False  # the character before was a backslash that counts
    for char in command:
        if quote == "'":
            if char == "'":
                quote = ""
            continue
        kept += char
        if escaped:
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == quote:
            quote = ""
        elif quote == "" and char in "'\"":
            quote = char
    return kept


def find_subcommand(tokens: list[str]) -> str | None:
    """Return the kubectl subcommand (e.g. "scale"), skipping global flags before it."""
    skip_next = False
    for token in tokens[1:]:
        if skip_next:
            skip_next = False
            continue
        if token.startswith("-"):
            skip_next = token in FLAGS_WITH_VALUE
            continue
        return token
    return None


def check(command: str) -> str | None:
    """Return a rejection reason, or None if the command may continue to parsing."""
    if not command.strip():
        return "empty command"
    if "\n" in command or "\r" in command:
        return "multi-line command"
    unquoted = outside_single_quotes(command)
    if "`" in unquoted or "$(" in unquoted:
        return "command substitution"
    if "$" in unquoted:
        return "shell variable ($)"
    if "#" in unquoted:
        return "comment character (#)"

    try:
        tokens = tokenize(command)
    except ValueError:
        return "unbalanced quotes"

    for token in tokens:
        if token and set(token) <= SHELL_OPERATOR_CHARS:
            return f"shell operator {token!r} (pipes, compound commands, redirects, subshells)"

    if tokens[0] != "kubectl":
        return "not a kubectl command"

    subcommand = find_subcommand(tokens)
    if subcommand is None:
        return "no kubectl subcommand"
    if subcommand in UNCHECKABLE_SUBCOMMANDS:
        return f"kubectl {subcommand} is interactive or its effect can't be checked"
    if subcommand in POLICY_BLOCKED_SUBCOMMANDS:
        return f"policy: kubectl {subcommand} opens network access to the cluster (it changes no object)"
    if subcommand in SETTINGS_SUBCOMMANDS:
        return f"policy: kubectl {subcommand} changes which cluster or user later commands reach"

    for i, token in enumerate(tokens):
        if token in INTERACTIVE_FLAGS or token.startswith(("--stdin=", "--tty=")):
            return f"interactive flag {token!r}"
        reads_stdin = token in ("-f", "--filename") and i + 1 < len(tokens) and tokens[i + 1] == "-"
        if reads_stdin or token in ("-f-", "--filename=-"):
            return "reads a manifest from stdin (-f -)"

    return None
