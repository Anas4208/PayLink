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

    assert len(operations) == 42
    assert ("/payments", "post") in operations
    assert ("/reconciliation/poll", "post") in operations
    # FR-6 and US-24: the admin surface, eleven routes over billers, services,
    # fee rules, limits and the audit log.
    assert ("/admin/billers", "post") in operations
    assert ("/admin/audit", "get") in operations
    # The routes the live run found missing: refund approval (US-30), switching a
    # biller or a service back on (US-07), and creating an agent (US-19).
    assert ("/payments/{reference}/refunds/{refund_id}/approve", "post") in operations
    assert ("/admin/billers/{code}/enable", "post") in operations
    assert ("/admin/billers/{code}/services/{service_id}/enable", "post") in operations
    assert ("/agents", "post") in operations
    # FR-21 and US-23: support blocking and unblocking an account, which the
    # fraud chain then enforces as its first rule.
    assert ("/admin/customers/{customer_id}/block", "post") in operations
    assert ("/admin/customers/{customer_id}/unblock", "post") in operations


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
