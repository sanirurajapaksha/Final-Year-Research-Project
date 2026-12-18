"""Read any kubectl command into a syntax tree (no LLM).

The grammar (commands, subcommands, aliases and flags) comes from kubectl's own help text
(kubectl_grammar.py, made by scripts/gen_kubectl_grammar.py). This module has no code for any one
command: it reads `kubectl scale`, `kubectl rollout restart` or `kubectl create secret generic` the
same way.

It follows kubectl's own rules (cobra and pflag):
- The command path is the leading words that name a command or one of its aliases:
  "top pods" is "top pod", "create deploy" is "create deployment".
- Flags are read with that command's grammar plus kubectl's global flags, so one short flag can mean
  different things: -f is --filename for delete but --follow for logs.
- A "bool" flag takes no value (--force), or one after "=" (--force=false).
- An "optional" flag takes a value only after "=" (--dry-run=server); alone it means its default.
- Any other flag takes the next word as its value, even one starting with "-" (--replicas -1).
- Short flags can be joined: -it is -i -t. -nprod and -n=prod both mean -n prod.
- A "list" flag may be repeated; its values are kept in order. Any other flag given twice is
  rejected: two values for one setting is ambiguous, so it is blocked.
- After "--" nothing is a flag. Those words are still arguments; dash_at says where "--" was.
- An unknown command or flag is rejected, as kubectl rejects it.

It reads syntax only. What a command changes is decided by parser.py.
"""

from dataclasses import dataclass

from argus.safety.command import prefilter
from argus.safety.command.kubectl_grammar import COMMANDS, GLOBAL


class ParseError(ValueError):
    """The command isn't in a form M3 can read, or is malformed."""


@dataclass(frozen=True)
class CommandAST:
    path: tuple[str, ...]  # the command, with aliases resolved, e.g. ("rollout", "restart")
    flags: dict[str, str | list[str]]  # long flag name -> value; a "list" flag -> its values
    args: tuple[str, ...]  # every other word, in order
    dash_at: int | None = None  # how many args came before "--"; None if there was no "--"

    @property
    def verb(self) -> str:
        return " ".join(self.path)


def build(command: str) -> CommandAST:
    """Read one kubectl command into a CommandAST. Raises ParseError if kubectl wouldn't accept it."""
    try:
        tokens = prefilter.tokenize(command)
    except ValueError:
        raise ParseError("unbalanced quotes") from None
    if not tokens or tokens[0] != "kubectl":
        raise ParseError("not a kubectl command")
    words = tokens[1:]

    path, path_positions = command_path(words)
    if not path:
        raise ParseError("no kubectl subcommand")
    node = COMMANDS[" ".join(path)]

    flags = {}
    args = []
    dash_at = None
    i = 0
    while i < len(words):
        word = words[i]
        if i in path_positions:
            i = i + 1
        elif word == "--":
            dash_at = len(args)
            for rest in words[i + 1 :]:
                args.append(rest)
            break
        elif word.startswith("--"):
            i = _read_long_flag(words, i, node, flags)
        elif word.startswith("-") and word != "-":
            i = _read_short_flags(words, i, node, flags)
        else:
            args.append(word)
            i = i + 1
    return CommandAST(tuple(path), flags, tuple(args), dash_at)


def command_path(words: list[str]) -> tuple[list[str], set[int]]:
    """Find the command the way kubectl does: skip flags, then follow the words that name a subcommand.

    Returns the path (canonical names) and the positions of those words in `words`.
    """
    path = []
    positions = set()
    node = COMMANDS[""]
    i = 0
    while i < len(words):
        word = words[i]
        if word == "--":
            break
        if word.startswith("-") and word != "-":
            if _takes_next_word(word, node):
                i = i + 2
            else:
                i = i + 1
            continue
        subcommands = node["subcommands"]
        if not subcommands:
            break
        if word not in subcommands:
            raise ParseError(f"unknown command {word!r} for {' '.join(['kubectl', *path])}")
        path.append(subcommands[word])
        positions.add(i)
        node = COMMANDS[" ".join(path)]
        i = i + 1
    return path, positions


def _takes_next_word(word: str, node: dict) -> bool:
    """While the command is still being found: does this flag use the next word as its value?

    kubectl's rule: yes, unless "=" is used, or the flag is known to take no value. An unknown flag is
    assumed to take a value. A joined short form (-it, -nprod) never takes the next word here.
    """
    if "=" in word:
        return False
    if word.startswith("--"):
        kind = _kind(word[2:], node)
    elif len(word) == 2:
        kind = _kind(_short_name(word[1], node), node)
    else:
        return False
    return kind not in ("bool", "optional")


def _read_long_flag(words: list[str], i: int, node: dict, flags: dict) -> int:
    """Read --name, --name=value or --name value at words[i]; return the next index."""
    name, equals, value = words[i][2:].partition("=")
    kind = _kind(name, node)
    if kind is None:
        raise ParseError(f"unknown flag --{name}")
    if equals:
        _store(flags, name, kind, value)
        return i + 1
    if kind == "bool":
        _store(flags, name, kind, "true")
        return i + 1
    if kind == "optional":
        _store(flags, name, kind, "")
        return i + 1
    if i + 1 >= len(words):
        raise ParseError(f"flag --{name} needs a value")
    _store(flags, name, kind, words[i + 1])
    return i + 2


def _read_short_flags(words: list[str], i: int, node: dict, flags: dict) -> int:
    """Read one or more short flags at words[i] (-n prod, -nprod, -n=prod, -it); return the next index."""
    letters = words[i][1:]
    next_i = i + 1
    while letters != "":
        letter = letters[0]
        name = _short_name(letter, node)
        if name is None:
            raise ParseError(f"unknown flag -{letter}")
        kind = _kind(name, node)
        if len(letters) > 2 and letters[1] == "=":
            value = letters[2:]
            letters = ""
        elif kind == "bool":
            value = "true"
            letters = letters[1:]
        elif kind == "optional":
            value = ""
            letters = letters[1:]
        elif len(letters) > 1:
            value = letters[1:]
            letters = ""
        elif next_i < len(words):
            value = words[next_i]
            next_i = next_i + 1
            letters = ""
        else:
            raise ParseError(f"flag -{letter} needs a value")
        _store(flags, name, kind, value)
    return next_i


def _kind(name: str | None, node: dict) -> str | None:
    """The flag's kind for this command ("bool", "value", "list", "optional"), or None if unknown."""
    if name in node["flags"]:
        return node["flags"][name]
    if name in GLOBAL["flags"]:
        return GLOBAL["flags"][name]
    return None


def _short_name(letter: str, node: dict) -> str | None:
    """The long name of a short flag for this command, or None if unknown."""
    if letter in node["short"]:
        return node["short"][letter]
    if letter in GLOBAL["short"]:
        return GLOBAL["short"][letter]
    return None


def _store(flags: dict, name: str, kind: str, value: str) -> None:
    """Keep a flag's value. A "list" flag collects its values; any other flag may appear once."""
    if kind == "list":
        if name not in flags:
            flags[name] = []
        flags[name].append(value)
        return
    if name in flags:
        raise ParseError(f"flag --{name} is given twice")
    flags[name] = value


def objects(args: list[str]) -> list[tuple[str, str]]:
    """Read kubectl's two ways to name objects: 'TYPE NAME1 NAME2 ...' or 'TYPE/NAME TYPE/NAME ...'.

    Returns (type in lower case, name) pairs. The name is "" when only types are given ('pods' or
    'pods,svc'): then the flags (-l, --all) choose the objects. The two forms can't be mixed, as in
    kubectl.
    """
    pairs = []
    if not args:
        return pairs
    if "/" in args[0]:
        for arg in args:
            kind, slash, name = arg.partition("/")
            if slash == "" or kind == "" or name == "" or "/" in name:
                raise ParseError(f"expected TYPE/NAME, got {arg!r}")
            pairs.append((kind.lower(), name))
        return pairs

    kinds = args[0].lower().split(",")
    for kind in kinds:
        if kind == "":
            raise ParseError(f"empty type in {args[0]!r}")
    names = args[1:]
    if not names:
        for kind in kinds:
            pairs.append((kind, ""))
        return pairs
    if len(kinds) > 1:
        raise ParseError("names can follow only one type")
    for name in names:
        if name == "" or "/" in name:
            raise ParseError(f"expected a name after {args[0]!r}, got {name!r}")
        pairs.append((kinds[0], name))
    return pairs
