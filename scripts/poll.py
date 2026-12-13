"""One pass over the payments that are due a re-query.

    python -m scripts.poll                 every due payment, up to --limit
    python -m scripts.poll --limit 50

Run it from cron, a worker, or by hand. It is deliberately one pass and one
process: nothing here schedules itself, so whoever runs it decides the cadence,
and the 1/5/15 minute schedule stays on the payment row where a restart cannot
lose it.

Exit codes: 0 success (including "nothing was due"), 1 failure (no database, or a
database error), 2 usage.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

import psycopg

from src.billers import build_all
from src.core import db
from src.core.polling import poll_due

DEFAULT_LIMIT = 100


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.poll",
        description="Re-query every payment whose next check is due.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_LIMIT,
        help=f"how many payments to check in one pass (default {DEFAULT_LIMIT})",
    )
    args = parser.parse_args(argv)
    if args.limit < 1:
        print("poll: --limit must be at least 1", file=sys.stderr)
        return 2

    try:
        # Autocommit: poll_due opens one transaction per payment and the biller is
        # called between two of them, so the pass must not sit in one transaction.
        conn = db.connect(autocommit=True)
    except (psycopg.Error, db.DatabaseNotConfigured) as exc:
        print(f"poll: cannot connect: {exc}", file=sys.stderr)
        return 1

    try:
        summary = poll_due(conn, build_all(), limit=args.limit)
        print(summary.report())
        return 0
    except psycopg.Error as exc:
        print(f"poll: database error: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
