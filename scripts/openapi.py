"""Write the OpenAPI schema the app serves to docs/openapi.json.

    python -m scripts.openapi            write docs/openapi.json
    python -m scripts.openapi --check    exit 1 if the file is out of date

The committed file is the contract the report links to and the one a reviewer can
read without starting the app, so it is generated rather than written: a route
that changes and a document that does not is exactly the drift this script
exists to prevent. tests/test_openapi_document.py fails when they disagree.

Exit codes: 0 success, 1 the file is out of date (with --check), 2 usage.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from src.app import app

DOCUMENT = Path(__file__).resolve().parents[1] / "docs" / "openapi.json"


def render() -> str:
    """The schema as text: sorted and indented, so two runs are byte-identical."""
    return json.dumps(app.openapi(), indent=2, sort_keys=True) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write the OpenAPI schema to docs/openapi.json")
    parser.add_argument(
        "--check",
        action="store_true",
        help="do not write: exit 1 when the committed file differs from the app",
    )
    args = parser.parse_args(argv)

    text = render()
    if args.check:
        current = DOCUMENT.read_text(encoding="utf-8") if DOCUMENT.exists() else ""
        if current != text:
            print(
                "docs/openapi.json is out of date: run python -m scripts.openapi",
                file=sys.stderr,
            )
            return 1
        print("docs/openapi.json matches the app")
        return 0

    DOCUMENT.write_text(text, encoding="utf-8")
    print(f"wrote {DOCUMENT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
