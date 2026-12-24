"""python -m borex.research.campaign55.worker_entry RUN_DIR DB CAMPAIGN_ID REPO_ROOT [--once]"""
from __future__ import annotations

import sys

from borex.research.campaign55.worker import worker_main


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    once = "--once" in args
    args = [a for a in args if a != "--once"]
    if len(args) < 4:
        print("usage: worker_entry RUN_DIR DB_PATH CAMPAIGN_ID REPO_ROOT [--once]", file=sys.stderr)
        return 2
    return worker_main(args[0], args[1], args[2], args[3], once=once)


if __name__ == "__main__":
    raise SystemExit(main())
