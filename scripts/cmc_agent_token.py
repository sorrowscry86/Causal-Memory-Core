#!/usr/bin/env python3
"""Create a CMC agent token.

    python scripts/cmc_agent_token.py beatrice --role write

Prints the token ONCE (give it to the agent) and the registry entry to append
to the CMC_AGENT_KEYS variable on Railway. The server only ever stores the
hash, so a leaked environment dump does not leak usable tokens.
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
from cmc_auth import ROLE_LEVELS, generate_token, hash_token, parse_registry  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("name", help="agent name, e.g. beatrice, codex, claude-desktop")
    ap.add_argument("--role", choices=sorted(ROLE_LEVELS), default="write")
    args = ap.parse_args()
    token = generate_token(args.name)
    entry = f"{args.name}:{args.role}:{hash_token(token)}"
    parse_registry(entry)  # validate before printing
    print(f"TOKEN (give to the agent, shown once): {token}")
    print(f"CMC_AGENT_KEYS entry (append, comma-separated): {entry}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
