"""The committed schema is the app's own schema, not a hand-written copy.

A reviewer reads docs/openapi.json instead of starting the app, so a route that
changes without the document changing would make the document a lie.
"""

from __future__ import annotations

import json
from pathlib import Path

from src.app import app

DOCUMENT = Path(__file__).resolve().parents[1] / "docs" / "openapi.json"


def test_the_committed_schema_matches_the_app():
    assert DOCUMENT.exists(), "docs/openapi.json is missing: run python -m scripts.openapi"
    assert json.loads(DOCUMENT.read_text(encoding="utf-8")) == json.loads(
        json.dumps(app.openapi())
    )


def test_the_schema_carries_every_operation_the_app_serves():
    operations = [
        (path, method)
        for path, methods in app.openapi()["paths"].items()
        for method in methods
        if method in {"get", "post", "put", "patch", "delete"}
    ]

    assert len(operations) == 36
    assert ("/payments", "post") in operations
    assert ("/reconciliation/poll", "post") in operations
    # FR-6 and US-24: the admin surface, nine routes over billers, services,
    # fee rules, limits and the audit log.
    assert ("/admin/billers", "post") in operations
    assert ("/admin/audit", "get") in operations


def test_every_operation_says_what_it_answers_with():
    """A route with no response model documents nothing a client can rely on."""
    undocumented = [
        f"{method.upper()} {path}"
        for path, methods in app.openapi()["paths"].items()
        for method, operation in methods.items()
        if method in {"get", "post", "put", "patch", "delete"}
        and not operation.get("responses", {}).get("200", {}).get("content")
        and not operation.get("responses", {}).get("201", {}).get("content")
    ]

    assert undocumented == []
