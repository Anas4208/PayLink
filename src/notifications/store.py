"""Where a delivery is written down, so a restart cannot forget it.

The worker records three things about a message: that it exists (PENDING), how
many attempts have failed, and how it ended (SENT or UNDELIVERED). All three are
a row in ``notification_deliveries`` (``db/migrations/0003``), not a list in
memory, which is what makes the retry survive the worker being replaced: the next
worker reads the attempt count it left behind.

The store is an interface with two implementations. ``PostgresDeliveryStore`` is
the real one. ``InMemoryDeliveryStore`` keeps the same records in a dict, so the
worker's behaviour can be tested without a database - and it models the restart
the same way the database does, by outliving the worker object that used it.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Protocol

import psycopg

from src.broker.events import message_key
from src.core import db
from src.notifications.models import DeliveryStatus, Message

# The table writes its states in capitals, like every other state column in this
# schema (payments.state, refunds.status); the enum the rest of the code uses is
# lower case because it is what the API shows a customer. One mapping, here, so
# the two cannot drift.
_STATUS_FROM_DB = {
    "PENDING": DeliveryStatus.PENDING,
    "SENT": DeliveryStatus.SENT,
    "UNDELIVERED": DeliveryStatus.UNDELIVERED,
}


class DeliveryRejected(Exception):
    """The database refused this message's delivery row, so retrying cannot help.

    A constraint the message violates is permanent: the same message is refused
    the same way on every attempt. It is separate from every other database error
    because the worker has to answer it differently. Requeueing it is a loop that
    never ends, and the retry policy in ``retry.py`` never gets to count an
    attempt, because the row it would count is the row that cannot be written.
    """


@dataclass(frozen=True)
class DeliveryRecord:
    """What is known about one message."""

    message_key: str
    status: DeliveryStatus
    attempts: int = 0
    last_error: str | None = None


class DeliveryStore(Protocol):
    """The record of every message the worker was given."""

    def claim(self, message: Message) -> DeliveryRecord:
        """Write the message down if it is new, and return the record as it stands.

        Idempotent on ``message_key``: the second call for the same message finds
        the first record and does not overwrite the attempts already made.
        """

    def record_attempt(self, message_key: str, *, attempts: int, error: str | None) -> None:
        """Save a failed attempt, before the next one is tried."""

    def finish(
        self,
        message_key: str,
        *,
        status: DeliveryStatus,
        attempts: int,
        error: str | None = None,
    ) -> None:
        """Record the outcome: SENT, or UNDELIVERED after the last attempt."""

    def recent(self, limit: int = 50) -> list[DeliveryRecord]:
        """The most recent deliveries, newest first. For support and for tests."""


class PostgresDeliveryStore:
    """The real store: one row per message in ``notification_deliveries``.

    A connection is opened per call and closed again. The worker handles a
    handful of messages a minute, so a pool would be machinery without a reason,
    and a short-lived connection cannot go stale between two messages.
    """

    def __init__(self, connect: Callable[[], psycopg.Connection] = db.connect) -> None:
        self._connect = connect

    def claim(self, message: Message) -> DeliveryRecord:
        key = message_key(message)
        try:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO notification_deliveries
                           (message_key, channel, template, recipient, subject, body,
                            payment_reference)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (message_key) DO NOTHING
                    """,
                    (
                        key,
                        message.channel.value,
                        message.template.value,
                        message.to,
                        message.subject,
                        message.body,
                        message.reference,
                    ),
                )
                row = conn.execute(
                    "SELECT status, attempts, last_error FROM notification_deliveries "
                    "WHERE message_key = %s",
                    (key,),
                ).fetchone()
        except (psycopg.errors.DataError, psycopg.errors.IntegrityError) as error:
            # The row itself is unacceptable: a template or a channel the schema
            # does not know, a value it will not take. The same message is refused
            # the same way however many times it is tried, so this is not a
            # failure the worker's attempts can do anything about. Everything else
            # a connection raises - a database briefly unreachable, a transaction
            # rolled back under us - stays an ordinary error, and the event goes
            # back on the queue for the next worker.
            raise DeliveryRejected(f"{key} refused by the database: {error}") from error
        if row is None:  # pragma: no cover - the insert above guarantees a row
            raise RuntimeError(f"no delivery row for {key} after inserting it")
        return DeliveryRecord(
            message_key=key,
            status=_STATUS_FROM_DB[row[0]],
            attempts=row[1],
            last_error=row[2],
        )

    def record_attempt(self, message_key: str, *, attempts: int, error: str | None) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE notification_deliveries "
                "SET attempts = %s, last_error = %s, updated_at = now() "
                "WHERE message_key = %s",
                (attempts, error, message_key),
            )

    def finish(
        self,
        message_key: str,
        *,
        status: DeliveryStatus,
        attempts: int,
        error: str | None = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE notification_deliveries "
                "SET status = %s, attempts = %s, last_error = %s, updated_at = now() "
                "WHERE message_key = %s",
                (status.value.upper(), attempts, error, message_key),
            )

    def recent(self, limit: int = 50) -> list[DeliveryRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT message_key, status, attempts, last_error "
                "FROM notification_deliveries ORDER BY created_at DESC LIMIT %s",
                (limit,),
            ).fetchall()
        return [
            DeliveryRecord(
                message_key=row[0],
                status=_STATUS_FROM_DB[row[1]],
                attempts=row[2],
                last_error=row[3],
            )
            for row in rows
        ]


class InMemoryDeliveryStore:
    """The same records in a dict, for tests and for a run with no database."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._records: dict[str, DeliveryRecord] = {}
        self._written: dict[str, datetime] = {}

    def claim(self, message: Message) -> DeliveryRecord:
        key = message_key(message)
        with self._lock:
            record = self._records.get(key)
            if record is None:
                record = DeliveryRecord(message_key=key, status=DeliveryStatus.PENDING)
                self._records[key] = record
                self._written[key] = datetime.now(timezone.utc)
            return record

    def record_attempt(self, message_key: str, *, attempts: int, error: str | None) -> None:
        with self._lock:
            current = self._records[message_key]
            self._records[message_key] = replace(
                current, attempts=attempts, last_error=error
            )

    def finish(
        self,
        message_key: str,
        *,
        status: DeliveryStatus,
        attempts: int,
        error: str | None = None,
    ) -> None:
        with self._lock:
            current = self._records[message_key]
            self._records[message_key] = replace(
                current, status=status, attempts=attempts, last_error=error
            )

    def recent(self, limit: int = 50) -> list[DeliveryRecord]:
        with self._lock:
            ordered = sorted(
                self._records.values(),
                key=lambda record: self._written[record.message_key],
                reverse=True,
            )
        return ordered[:limit]

    def get(self, message_key: str) -> DeliveryRecord | None:
        with self._lock:
            return self._records.get(message_key)


__all__ = [
    "DeliveryRecord",
    "DeliveryRejected",
    "DeliveryStore",
    "InMemoryDeliveryStore",
    "PostgresDeliveryStore",
]
