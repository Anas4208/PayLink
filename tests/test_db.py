"""Tests for the one place that reads DATABASE_URL.

The migration runner needs a connection that is not inside a transaction it did
not open, so ``connect`` takes ``autocommit``. The rest is the loud failure the
API layer relies on when the environment is not configured.
"""

from __future__ import annotations

import pytest

from src.core import db


def test_database_url_refuses_a_blank_value(monkeypatch):
    monkeypatch.setenv(db.DATABASE_URL_ENV, "   ")
    with pytest.raises(db.DatabaseNotConfigured, match="DATABASE_URL is not set"):
        db.database_url()


def test_connect_can_ask_for_autocommit(db_url, monkeypatch):
    monkeypatch.setenv(db.DATABASE_URL_ENV, db_url)
    connection = db.connect(autocommit=True)
    try:
        assert connection.autocommit is True
    finally:
        connection.close()


def test_connect_is_not_autocommit_by_default(db_url, monkeypatch):
    monkeypatch.setenv(db.DATABASE_URL_ENV, db_url)
    connection = db.connect()
    try:
        assert connection.autocommit is False
    finally:
        connection.close()
