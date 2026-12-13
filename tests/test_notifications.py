"""The Notifications module on its own.

Brief section 3.1: "SMS, email and push messages with retry; message templates".
Section 2.6 fixes the rule this file is mostly about: "An SMS or email that fails
is retried 3 times, then marked undelivered."

Every provider here is a fake, so none of this needs a credential or a network.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

from src.core.types import Payment, PaymentState
from src.notifications import (
    Channel,
    ChannelKind,
    Delivery,
    DeliveryStatus,
    EmailProvider,
    Message,
    Notifier,
    PushProvider,
    RetryPolicy,
    SmsProvider,
    Template,
    payment_completed,
    payment_processing,
)


def a_payment(state: PaymentState = PaymentState.COMPLETED) -> Payment:
    now = datetime.now(timezone.utc)
    return Payment(
        id=uuid4(),
        reference="PL7F3A9C2E4B18",
        idempotency_key="key-1",
        customer_id=uuid4(),
        agent_id=None,
        service_id=uuid4(),
        account="EL-100010",
        amount=Decimal("250.00"),
        fee=Decimal("3.75"),
        total=Decimal("253.75"),
        currency="EGP",
        state=state,
        biller_reference="EL-F093C93015",
        error_code=None,
        error_message=None,
        created_at=now,
        updated_at=now,
    )


def a_message(channel: ChannelKind = ChannelKind.SMS) -> Message:
    return Message(
        to="+201000000001",
        template=Template.PAYMENT_COMPLETED,
        body="Your payment is done.",
        reference="PL7F3A9C2E4B18",
        channel=channel,
    )


class BlockingProvider(Channel):
    """Blocks inside send() until the test lets it go, to prove nothing waits for it."""

    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        self.sent: list[Message] = []

    def send(self, message: Message) -> None:
        self.started.set()
        assert self.release.wait(timeout=5), "the test never released the provider"
        self.sent.append(message)


def a_notifier(providers: dict, *, sleeps: list[float] | None = None):
    """A notifier whose backoff is recorded instead of slept.

    It takes the policy's own attempt limit, so a test that counts attempts is
    counting the number the system would really use.
    """
    recorded = sleeps if sleeps is not None else []
    return Notifier(
        providers,
        policy=RetryPolicy(base_delay_seconds=0.5, factor=2.0),
        sleep=recorded.append,
    )


# --- the three channels -----------------------------------------------------


def test_a_message_goes_out_on_its_own_channel():
    sms, email, push = SmsProvider(), EmailProvider(), PushProvider()
    notifier = a_notifier(
        {ChannelKind.SMS: sms, ChannelKind.EMAIL: email, ChannelKind.PUSH: push}
    )

    notifier.notify(a_message(ChannelKind.SMS))
    assert notifier.wait_until_idle(timeout=5)

    assert [message.template for message in sms.sent] == [Template.PAYMENT_COMPLETED]
    assert email.sent == []
    assert push.sent == []
    notifier.stop()


def test_every_channel_kind_has_a_fake_provider():
    sms, email, push = SmsProvider(), EmailProvider(), PushProvider()
    notifier = a_notifier(
        {ChannelKind.SMS: sms, ChannelKind.EMAIL: email, ChannelKind.PUSH: push}
    )

    for channel in ChannelKind:
        notifier.notify(a_message(channel))
    assert notifier.wait_until_idle(timeout=5)

    assert len(sms.sent) == 1
    assert len(email.sent) == 1
    assert len(push.sent) == 1
    assert notifier.deliveries[-1].status is DeliveryStatus.SENT
    notifier.stop()


def test_the_fakes_never_need_a_credential():
    """They are the default everywhere, so a local run sends nothing real."""
    for provider in (SmsProvider(), EmailProvider(), PushProvider()):
        provider.send(a_message(provider.channel))

        assert len(provider.sent) == 1


# --- retry with backoff, then undelivered ----------------------------------


def test_a_provider_that_fails_is_retried_with_backoff():
    sleeps: list[float] = []
    sms = SmsProvider(failures=2)
    notifier = a_notifier({ChannelKind.SMS: sms}, sleeps=sleeps)

    notifier.notify(a_message())
    assert notifier.wait_until_idle(timeout=5)

    delivery = notifier.deliveries[0]
    assert delivery.status is DeliveryStatus.SENT
    assert delivery.attempts == 3
    assert len(sms.sent) == 1
    assert len(sms.refused) == 2
    assert sleeps == [0.5, 1.0]  # base, then base * factor
    notifier.stop()


def test_a_provider_that_never_answers_marks_the_message_undelivered():
    sleeps: list[float] = []
    sms = SmsProvider(failures=99)
    notifier = a_notifier({ChannelKind.SMS: sms}, sleeps=sleeps)

    notifier.notify(a_message())
    assert notifier.wait_until_idle(timeout=5)

    delivery = notifier.deliveries[0]
    assert delivery.status is DeliveryStatus.UNDELIVERED
    assert delivery.attempts == 4
    assert "down" in (delivery.last_error or "")
    assert sms.sent == []
    assert sleeps == [0.5, 1.0, 2.0]  # no wait after the last attempt
    notifier.stop()


def test_the_briefs_retry_rule_is_the_default_policy():
    policy = RetryPolicy()

    assert policy.attempts == 4  # the first send plus three retries
    assert policy.delay_for(1) == 0.5
    assert policy.delay_for(2) == 1.0
    assert policy.delay_for(3) == 2.0
    assert policy.delay_for(4) == 4.0


def test_a_channel_with_no_provider_is_undelivered_without_retrying():
    sleeps: list[float] = []
    notifier = a_notifier({ChannelKind.SMS: SmsProvider()}, sleeps=sleeps)

    notifier.notify(a_message(ChannelKind.PUSH))
    assert notifier.wait_until_idle(timeout=5)

    delivery = notifier.deliveries[0]
    assert delivery.status is DeliveryStatus.UNDELIVERED
    assert delivery.attempts == 0
    assert "push" in (delivery.last_error or "")
    assert sleeps == []
    notifier.stop()


# --- sending never blocks the caller ---------------------------------------


def test_notify_returns_before_the_provider_does():
    provider = BlockingProvider()
    notifier = a_notifier({ChannelKind.SMS: provider})

    started = time.monotonic()
    notifier.notify(a_message())
    elapsed = time.monotonic() - started

    assert elapsed < 0.2, "notify() waited for the provider"
    assert provider.started.wait(timeout=5), "the provider was never called"
    provider.release.set()
    assert notifier.wait_until_idle(timeout=5)
    assert len(provider.sent) == 1
    notifier.stop()


def test_the_delivery_log_keeps_one_record_per_message():
    sms = SmsProvider(failures=0)
    notifier = a_notifier({ChannelKind.SMS: sms})

    notifier.notify(a_message())
    notifier.notify(a_message(ChannelKind.PUSH))  # no provider for push
    assert notifier.wait_until_idle(timeout=5)

    statuses = [delivery.status for delivery in notifier.deliveries]
    assert statuses == [DeliveryStatus.SENT, DeliveryStatus.UNDELIVERED]
    assert all(isinstance(delivery, Delivery) for delivery in notifier.deliveries)
    notifier.stop()


# --- templates --------------------------------------------------------------


def test_the_processing_template_says_so():
    message = payment_processing(a_payment(PaymentState.UNKNOWN), to="+201000000001")

    assert message.template is Template.PAYMENT_PROCESSING
    assert message.channel is ChannelKind.SMS
    assert "being processed" in message.body.lower()
    assert message.reference == "PL7F3A9C2E4B18"


def test_the_completed_template_carries_the_amount_and_the_reference():
    message = payment_completed(a_payment(), to="+201000000001")

    assert message.template is Template.PAYMENT_COMPLETED
    assert "250.00" in message.body
    assert "PL7F3A9C2E4B18" in message.body


def test_an_email_template_has_a_subject():
    message = payment_completed(
        a_payment(), to="sara@example.test", channel=ChannelKind.EMAIL
    )

    assert message.channel is ChannelKind.EMAIL
    assert message.subject


def test_a_message_defaults_to_sms():
    assert a_message().channel is ChannelKind.SMS
    assert Message(to="+201000000001", template=Template.PAYMENT_COMPLETED, body="x").channel is (
        ChannelKind.SMS
    )
