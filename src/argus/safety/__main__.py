"""Check write commands with M3 from the command line.

    python -m argus.safety --state STATE.json "kubectl scale deployment geo --replicas=1 -n hotel-reservation"
    python -m argus.safety --state STATE.json          (no command: type commands one after another)

STATE.json is the cluster state. Exit code for one command: 0 for APPROVE, 1 for BLOCK.
"""

from dotenv import load_dotenv


def main(argv: list[str] | None = None) -> int:
    """Read the arguments, check the command(s) with verify() and print each verdict."""
    raise NotImplementedError


if __name__ == "__main__":
    # Settings and the LLM key from .env in the current folder; variables already set win.
    load_dotenv(".env")
    raise SystemExit(main())
