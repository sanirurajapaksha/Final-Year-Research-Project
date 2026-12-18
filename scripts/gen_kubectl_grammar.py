"""Generate src/argus/safety/command/kubectl_grammar.py from kubectl's own help text.

Run it on the machine whose kubectl the agents use (for SREGym: the WSL machine), then format:

    python3 scripts/gen_kubectl_grammar.py
    ruff format src/argus/safety/command/kubectl_grammar.py

For every kubectl command and subcommand it reads `kubectl <command> --help`:
- the subcommands and their aliases ("top pods" means "top pod");
- each flag, its short letter, and its kind, from its default value:
  false/true -> "bool" (takes no value), [] -> "list" (takes a value and may be repeated),
  anything else -> "value" (takes a value).

A "value" flag can still have a built-in value for when it is given alone (e.g. --dry-run).
kubectl then reads a value for it only after "=". To find these flags, the script runs
`kubectl <command> --<flag>` with no value: kubectl answers "flag needs an argument" unless the flag
has a built-in value. Those flags are marked "optional".

It contacts no cluster: kubectl runs with a throwaway HOME, a kubeconfig whose only server is
https://127.0.0.1:1 (nothing listens there), and no resource names. `proxy` and `port-forward` are
not probed, because they open local network listeners.
"""

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

OUTPUT = (
    Path(__file__).resolve().parent.parent / "src" / "argus" / "safety" / "command" / "kubectl_grammar.py"
)

# One flag line in kubectl's help: "    -f, --filename=[]:" or "    --all=false:".
FLAG_LINE = re.compile(r"^    (?:-(\w), )?--([\w-]+)=(.*):$")

NOT_PROBED = {"proxy", "port-forward"}

DEAD_KUBECONFIG = """apiVersion: v1
kind: Config
clusters:
- name: none
  cluster:
    server: https://127.0.0.1:1
users:
- name: none
  user: {}
contexts:
- name: none
  context:
    cluster: none
    user: none
current-context: none
"""


def run_kubectl(args: list[str], home: str) -> str:
    """Run kubectl with the throwaway HOME and kubeconfig; return stdout and stderr together."""
    env = dict(os.environ)
    env["HOME"] = home
    env["KUBECONFIG"] = os.path.join(home, "config")
    result = subprocess.run(["kubectl", *args], capture_output=True, text=True, env=env, cwd=home, timeout=30)
    return result.stdout + result.stderr


def kind_of(default: str) -> str:
    """A flag's kind, from the default value kubectl's help prints."""
    if default in ("false", "true"):
        return "bool"
    if default.startswith("["):
        return "list"
    return "value"


def read_help(text: str) -> tuple[list[str], list[str], dict[str, str], dict[str, str]]:
    """Return (subcommands, aliases, flags {name: kind}, short {letter: name}) from help text.

    A line at column 0 ending in ":" starts a section. Subcommands are listed under sections
    named "... Commands ...:"; plugins ("Subcommands provided by plugins:") are left out.
    """
    subcommands = []
    aliases = []
    flags = {}
    short = {}
    section = ""
    for line in text.splitlines():
        if line != "" and not line.startswith(" ") and line.endswith(":"):
            section = line
        elif "Commands" in section and line.startswith("  ") and line.strip() != "":
            subcommands.append(line.split()[0])
        elif section == "Aliases:" and line.strip() != "":
            for alias in line.split(","):
                aliases.append(alias.strip())
        elif "option" in section.lower():
            match = FLAG_LINE.match(line)
            if match:
                letter, name, default = match.groups()
                flags[name] = kind_of(default)
                if letter:
                    short[letter] = name
    return subcommands, aliases, flags, short


def has_builtin_value(command: list[str], name: str, home: str) -> bool:
    """True if kubectl accepts --<name> with no value after `command`."""
    output = run_kubectl([*command, "--" + name], home)
    return "flag needs an argument" not in output


def mark_optional(command: list[str], flags: dict[str, str], home: str) -> None:
    """Change "value" to "optional" for each flag that has a built-in value."""
    for name in flags:
        if flags[name] == "value" and has_builtin_value(command, name, home):
            flags[name] = "optional"


def visit(path: list[str], commands: dict, home: str) -> list[str]:
    """Read one command's help, then each subcommand's. Returns the command's aliases."""
    subcommands, aliases, flags, short = read_help(run_kubectl([*path, "--help"], home))
    if path and path[0] not in NOT_PROBED:
        mark_optional(path, flags, home)
    names = {}
    for sub in subcommands:
        for alias in visit([*path, sub], commands, home):
            names[alias] = sub
        names[sub] = sub
    commands[" ".join(path)] = {"subcommands": names, "flags": flags, "short": short}
    return aliases


def client_version(home: str) -> str:
    """kubectl's own version, e.g. v1.32.5."""
    for line in run_kubectl(["version", "--client"], home).splitlines():
        if line.startswith("Client Version:"):
            return line.split(":", 1)[1].strip()
    raise SystemExit("could not read kubectl's version")


def main() -> None:
    with tempfile.TemporaryDirectory() as home:
        Path(home, "config").write_text(DEAD_KUBECONFIG)
        version = client_version(home)
        _, _, global_flags, global_short = read_help(run_kubectl(["options"], home))
        mark_optional(["version", "--client"], global_flags, home)
        commands = {}
        visit([], commands, home)

    text = (
        '"""kubectl\'s grammar: commands, aliases and flags. Generated: do not edit by hand.\n\n'
        f"Made by scripts/gen_kubectl_grammar.py from the help text of kubectl {version}.\n"
        'Flag kinds: "bool" takes no value (or one after "="), "value" takes the next word,\n'
        '"list" takes the next word and may be repeated, "optional" takes a value only after "=".\n'
        '"""\n\n'
        f"KUBECTL_VERSION = {json.dumps(version)}\n\n"
        f"GLOBAL = {json.dumps({'flags': global_flags, 'short': global_short}, indent=4, sort_keys=True)}\n\n"
        f"COMMANDS = {json.dumps(commands, indent=4, sort_keys=True)}\n"
    )
    OUTPUT.write_text(text)
    print(f"wrote {OUTPUT} ({len(commands)} commands, kubectl {version})")


if __name__ == "__main__":
    main()
