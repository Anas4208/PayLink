"""One reconciliation pass: read a biller's settlement file, compare, report.

    python -m scripts.reconcile --biller NETCO --file var/netco/results-2026-12-16.csv
    python -m scripts.reconcile --biller NETCO --file results.csv --date 2026-12-16 \
        --report var/reconciliation/2026-12-16.txt

Run it from cron after the file lands. Nothing here changes a payment: the pass
reads the file, reads the payments table, and writes the report a support person
works through. Whoever runs it decides when, and running it twice is harmless
because it writes nothing to the database.

Exit codes, the same shape as scripts/poll.py: 0 the pass ran (with or without
differences; the report says which), 1 the pass could not run (no database, no
file, a database error), 2 usage.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from datetime import date

import psycopg

from src.core import db
from src.core.settlement import read_settlement_file, reconcile


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.reconcile",
        description="Compare one biller's settlement file with the payments table.",
    )
    parser.add_argument("--biller", required=True, help="the biller code the file belongs to")
    parser.add_argument("--file", required=True, help="the settlement file to read")
    parser.add_argument(
        "--date",
        default=None,
        help="the day the file covers, YYYY-MM-DD (default: today)",
    )
    parser.add_argument("--report", default=None, help="write the report here as well")
    args = parser.parse_args(argv)

    try:
        settled_on = date.fromisoformat(args.date) if args.date else date.today()
    except ValueError:
        print(f"reconcile: --date {args.date!r} is not a date", file=sys.stderr)
        return 2

    try:
        settlement = read_settlement_file(args.file)
    except OSError as exc:
        print(f"reconcile: cannot read {args.file}: {exc}", file=sys.stderr)
        return 1

    try:
        conn = db.connect()
    except (psycopg.Error, db.DatabaseNotConfigured) as exc:
        print(f"reconcile: cannot connect: {exc}", file=sys.stderr)
        return 1

    try:
        report = reconcile(
            conn, settlement, biller_code=args.biller, settled_on=settled_on
        )
        rendered = report.render()
        print(rendered)
        if args.report:
            with open(args.report, "w", encoding="utf-8") as handle:
                handle.write(rendered + "\n")
        return 0
    except psycopg.Error as exc:
        print(f"reconcile: database error: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
