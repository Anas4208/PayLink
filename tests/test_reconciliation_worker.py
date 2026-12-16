"""Reconciliation through the broker: asked for by an event, and it answers with one.

Two halves of the same claim:

- the re-query pass runs because a ``reconciliation.requested`` event arrived, not
  because somebody remembered to run a script;
- a pass that settles a payment publishes the customer's message, so a payment a
  re-query completed is no longer settled silently.
"""

from __future__ import annotations

import psycopg
from conftest import AMOUNT, REFERENCE, payment_state, set_next_check

from src.billers import DEFAULT_DEADLINE_SECONDS, BillerInterface
from src.broker.events import (
    NOTIFICATION_QUEUE,
    NOTIFICATION_REQUESTED,
    message_from_event,
    reconciliation_requested,
)
from src.broker.memory import InMemoryBroker
from src.broker.publisher import BrokerPublisher
from src.notifications.models import Template
from src.reconciliation.worker import ReconciliationWorker


class ScriptedBiller(BillerInterface):
    """A biller whose check_status answer the test decides."""

    code = "TOPUPNET"
    name = "Scripted"

    def __init__(self, outcome) -> None:
        self.outcome = outcome
        self.calls: list[str] = []

    def inquiry(self, request, *, deadline_seconds: float = DEFAULT_DEADLINE_SECONDS):
        raise NotImplementedError

    def pay(self, request, *, deadline_seconds: float = DEFAULT_DEADLINE_SECONDS):
        raise NotImplementedError

    def check_status(self, reference: str, *, deadline_seconds: float = DEFAULT_DEADLINE_SECONDS):
        from src.billers.models import PaymentResult

        self.calls.append(reference)
        return PaymentResult(
            biller="TOPUPNET",
            reference=reference,
            outcome=self.outcome,
            amount=AMOUNT,
            biller_reference="TU-F093C93015",
        )


def a_worker(db_url, biller):
    """A worker that opens its own connection per pass, as the real one does."""
    broker = InMemoryBroker()
    publisher = BrokerPublisher(broker, retry_delay_seconds=0.0)
    worker = ReconciliationWorker(
        lambda: psycopg.connect(db_url, autocommit=True), {biller.code: biller}, publisher
    )
    return worker, publisher, broker


def test_a_request_runs_one_pass(conn, db_url, make_payment):
    from src.billers.models import BillerOutcome

    payment = make_payment(state="SENT_TO_BILLER", reference="PL000000000RW1")
    set_next_check(conn, payment, minutes=-1)
    biller = ScriptedBiller(BillerOutcome.PENDING)
    worker, _publisher, _broker = a_worker(db_url, biller)

    assert worker.handle(reconciliation_requested(limit=10)) is True

    assert biller.calls == ["PL000000000RW1"], "the pass did not ask the biller"
    assert payment_state(conn, payment) == "SENT_TO_BILLER"


def test_a_payment_the_pass_settles_publishes_the_receipt(conn, db_url, make_payment):
    from src.billers.models import BillerOutcome

    payment = make_payment(state="UNKNOWN", reference="PL000000000RW2")
    set_next_check(conn, payment, minutes=-1)
    worker, publisher, broker = a_worker(db_url, ScriptedBiller(BillerOutcome.ACCEPTED))

    assert worker.handle(reconciliation_requested()) is True
    assert payment_state(conn, payment) == "COMPLETED"

    assert publisher.wait_until_idle(5.0)
    event = broker.take(NOTIFICATION_QUEUE)
    assert event is not None, "a payment settled by a re-query told the customer nothing"
    assert event.type == NOTIFICATION_REQUESTED
    message = message_from_event(event)
    assert message.template is Template.PAYMENT_COMPLETED
    assert message.reference == "PL000000000RW2"
    assert message.to == "+201000000001"
    assert "250.00" in message.body


def test_a_pass_that_changes_nothing_publishes_nothing(conn, db_url, make_payment):
    from src.billers.models import BillerOutcome

    payment = make_payment(state="UNKNOWN", reference="PL000000000RW3")
    set_next_check(conn, payment, minutes=-1)
    worker, publisher, broker = a_worker(db_url, ScriptedBiller(BillerOutcome.PENDING))

    assert worker.handle(reconciliation_requested()) is True
    assert publisher.wait_until_idle(5.0)

    assert broker.depth(NOTIFICATION_QUEUE) == 0
    assert payment_state(conn, payment) == "UNKNOWN"


def test_an_event_for_another_queue_is_acked_and_runs_nothing(conn, db_url, make_payment):
    from src.broker.events import notification_requested
    from src.notifications.models import ChannelKind, Message
    from src.notifications.models import Template as TemplateKind

    payment = make_payment(reference="PL000000000RW4")
    set_next_check(conn, payment, minutes=-1)
    biller = ScriptedBiller.__new__(ScriptedBiller)
    biller.calls = []
    worker, _publisher, _broker = a_worker(db_url, biller)

    other = notification_requested(
        Message(
            to="+201000000001",
            template=TemplateKind.PAYMENT_COMPLETED,
            body="done",
            channel=ChannelKind.SMS,
            reference=REFERENCE,
        )
    )

    assert worker.handle(other) is True
    assert biller.calls == []


def test_the_limit_on_the_request_is_the_limit_on_the_pass(conn, db_url, make_payment):
    from src.billers.models import BillerOutcome

    first = make_payment(state="SENT_TO_BILLER", reference="PL000000000RW5")
    second = make_payment(state="SENT_TO_BILLER", reference="PL000000000RW6")
    set_next_check(conn, first, minutes=-2)
    set_next_check(conn, second, minutes=-1)
    biller = ScriptedBiller(BillerOutcome.PENDING)
    worker, _publisher, _broker = a_worker(db_url, biller)

    assert worker.handle(reconciliation_requested(limit=1)) is True

    assert len(biller.calls) == 1
