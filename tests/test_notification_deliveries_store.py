"""The delivery table: the record that makes a restart harmless.

This is the database half of ``test_notification_worker.py``. What it has to
prove is that the three facts the worker depends on are rows: the message exists
(PENDING), how many attempts have failed, and how it ended.
"""

from __future__ import annotations

import psycopg
import pytest

from src.notifications.models import ChannelKind, DeliveryStatus, Message, Template
from src.notifications.store import PostgresDeliveryStore


@pytest.fixture()
def store(db_url):
    return PostgresDeliveryStore(connect=lambda: psycopg.connect(db_url, autocommit=True))


@pytest.fixture(autouse=True)
def clean(conn):
    conn.execute("DELETE FROM notification_deliveries")
    yield
    conn.execute("DELETE FROM notification_deliveries")


def a_message(reference: str = "PL000000000ST1", **overrides) -> Message:
    fields = {
        "to": "+201000000001",
        "template": Template.PAYMENT_COMPLETED,
        "body": "Your payment of 250.00 EGP is complete.",
        "channel": ChannelKind.SMS,
        "reference": reference,
    }
    fields.update(overrides)
    return Message(**fields)


def test_a_new_message_is_written_down_pending(store):
    record = store.claim(a_message())

    assert record.status is DeliveryStatus.PENDING
    assert record.attempts == 0
    assert record.last_error is None


def test_claiming_the_same_message_twice_does_not_reset_the_attempts(store):
    first = store.claim(a_message())
    store.record_attempt(first.message_key, attempts=2, error="the provider is down")

    second = store.claim(a_message())

    assert second.message_key == first.message_key
    assert second.attempts == 2
    assert second.status is DeliveryStatus.PENDING


def test_the_outcome_is_a_row(store):
    record = store.claim(a_message())

    store.finish(
        record.message_key,
        status=DeliveryStatus.UNDELIVERED,
        attempts=4,
        error="the provider is down",
    )

    saved = store.claim(a_message())
    assert saved.status is DeliveryStatus.UNDELIVERED
    assert saved.attempts == 4
    assert "down" in (saved.last_error or "")


def test_recent_lists_the_newest_first_and_can_be_limited(store):
    older = store.claim(a_message(reference="PL000000000ST1"))
    newer = store.claim(a_message(reference="PL000000000ST2"))

    recent = store.recent(limit=1)

    assert [record.message_key for record in recent] == [newer.message_key]
    assert older.message_key not in [record.message_key for record in recent]


def test_the_body_and_the_recipient_are_kept_for_support(store, conn):
    store.claim(a_message())

    row = conn.execute(
        "SELECT recipient, channel, template, body, payment_reference "
        "FROM notification_deliveries"
    ).fetchone()

    assert row[0] == "+201000000001"
    assert row[1] == "sms"
    assert row[2] == "payment_completed"
    assert "250.00" in row[3]
    assert row[4] == "PL000000000ST1"
