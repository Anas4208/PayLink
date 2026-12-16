"""What the system says, rendered per channel.

One template, one function, so the wording lives in one place and the caller only
says which payment it is about and where it goes. The brief's section 3.1 asks
for templates; section 2.7 case 2 asks for the processing message, section 2.2
step 8 for the receipt, and US-16 for a refusal with a "mapped, clear reason".
"""

from __future__ import annotations

from dataclasses import replace

from src.core.types import Payment, PaymentState
from src.notifications.models import ChannelKind, Message, Template

SUBJECTS = {
    Template.PAYMENT_PROCESSING: "Your PayLink payment is being processed",
    Template.PAYMENT_COMPLETED: "Your PayLink payment is complete",
    Template.PAYMENT_FAILED: "Your PayLink payment did not go through",
    Template.PAYMENT_REFUSED: "PayLink could not take that payment",
}

# US-16 asks for a "mapped, clear reason": the code the adapter returned picks
# the sentence a customer can act on. A code nobody has written a sentence for
# gets the general one, and the biller's own error_message is never copied into a
# message, because it is written for support rather than for the person paying.
REFUSAL_REASONS = {
    "AQUACO_AMOUNT_ABOVE_BILL": "The amount is more than the outstanding bill for this meter.",
}

REFUSAL_FALLBACK = "The biller could not accept this payment."

# A payment refused before it was made (FR-18, FR-19, FR-21) says nothing about a
# biller: nothing was sent anywhere and nothing was held. So it gets its own
# lead-in and then the reason the core refused it, in the core's own words, which
# name the numbers a customer needs ("a BASIC account can pay at most 1000.00 EGP
# in one payment"). One sentence per rule would only repeat that in other words.
REFUSAL_LEAD = "PayLink could not take this payment."

# The one thing a refusal cannot say for itself: what to do about it. Keyed by
# the same code the HTTP answer carries ("account_blocked" in
# src/api/errors.py), so the message and the status cannot drift apart.
REFUSAL_ADVICE = {
    "account_blocked": "Contact support if you think that is wrong.",
}


def payment_processing(
    payment: Payment, to: str, *, channel: ChannelKind = ChannelKind.SMS
) -> Message:
    """Section 2.7 case 2: the customer is told it is being processed."""
    return _render(
        payment,
        to,
        channel,
        Template.PAYMENT_PROCESSING,
        (
            f"Your payment of {payment.amount} {payment.currency} "
            f"(reference {payment.reference}) is being processed. "
            "The biller has not answered yet; we will confirm it as soon as it does."
        ),
    )


def payment_completed(
    payment: Payment, to: str, *, channel: ChannelKind = ChannelKind.SMS
) -> Message:
    """Section 2.2 step 8: the receipt."""
    return _render(
        payment,
        to,
        channel,
        Template.PAYMENT_COMPLETED,
        (
            f"Your payment of {payment.amount} {payment.currency} "
            f"(reference {payment.reference}) is complete. "
            f"PayLink fee {payment.fee} {payment.currency}, total {payment.total} {payment.currency}."
        ),
    )


def payment_failed(
    payment: Payment, to: str, *, biller: str, channel: ChannelKind = ChannelKind.SMS
) -> Message:
    """US-13 and US-16: the biller refused, the money is back, and here is why.

    The amount named is the total that was held, because that is the money the
    customer was missing and has just been given back.
    """
    return _render(
        payment,
        to,
        channel,
        Template.PAYMENT_FAILED,
        (
            f"PayLink: {biller} refused your {payment.currency} {payment.total} payment "
            f"(reference {payment.reference}). {_refusal_reason(payment)} "
            f"We have returned {payment.currency} {payment.total} to your wallet, "
            "so nothing was charged."
        ),
    )


def payment_refused(
    *,
    to: str,
    code: str,
    detail: str,
    channel: ChannelKind = ChannelKind.SMS,
) -> Message:
    """US-21 and US-23: a payment refused before it was made, and why.

    There is no payment here and nothing was held, so this never promises a
    refund: it says the payment was not taken and repeats the reason in the
    core's own words, because "your payment was refused" on its own tells a
    customer nothing they can act on.
    """
    body = " ".join(
        part
        for part in (
            REFUSAL_LEAD,
            _sentence(detail),
            REFUSAL_ADVICE.get(code, ""),
        )
        if part
    )
    return Message(
        to=to,
        template=Template.PAYMENT_REFUSED,
        body=body,
        channel=channel,
        subject=(
            SUBJECTS[Template.PAYMENT_REFUSED]
            if channel is ChannelKind.EMAIL
            else None
        ),
    )


def notice_for(
    payment: Payment, *, to: str, biller: str, channel: ChannelKind = ChannelKind.SMS
) -> Message | None:
    """The one message this payment owes the customer, or none.

    Which states speak is a decision about what we say rather than about money,
    so it lives here with the wording. COMPLETED gets the receipt (section 2.2
    step 8), UNKNOWN is told it is being processed (section 2.7 case 2), and
    REFUNDED is told the biller refused it and the money is back (US-13, US-16).
    Anything else is silent.
    """
    if payment.state is PaymentState.COMPLETED:
        return payment_completed(payment, to, channel=channel)
    if payment.state is PaymentState.UNKNOWN:
        return payment_processing(payment, to, channel=channel)
    if payment.state is PaymentState.REFUNDED:
        return payment_failed(payment, to, biller=biller, channel=channel)
    return None


# FR-22 (US-27, a Must): "an SMS and a push message when my payment completes or
# fails." Those two outcomes are said twice, once per channel. Every other state
# keeps the single SMS the system has always sent: the "being processed" message
# of section 2.7 case 2 is not what FR-22 names, and giving it a second channel
# would be a change nobody asked for.
DUAL_CHANNEL_STATES = frozenset({PaymentState.COMPLETED, PaymentState.REFUNDED})


def notices_for(payment: Payment, *, to: str, biller: str) -> list[Message]:
    """Every message this payment owes the customer, one per channel (FR-22).

    ``notice_for`` answers what a payment says; this answers what it says and
    where each copy goes. A completion and a failure are said over SMS and over
    push with the same words, because one template is what keeps the two from
    drifting apart: the customer reading a notification and the customer reading
    a text are being told the same thing about the same payment.

    ``to`` is the customer's handset for both channels. A push provider delivers
    to a device, and the phone number is the only device identity this schema has
    (``customers.phone``); a device-token table is a separate change and FR-22
    does not ask for one.

    A state that says nothing returns an empty list, so a caller notifies every
    message it is given and never has to know which states speak.
    """
    notice = notice_for(payment, to=to, biller=biller)
    if notice is None:
        return []
    if payment.state not in DUAL_CHANNEL_STATES:
        return [notice]
    return [notice, _on_push(notice)]


def _on_push(message: Message) -> Message:
    """The same message on the push channel: same words, same reference, same clock."""
    return replace(message, channel=ChannelKind.PUSH)

def _sentence(text: str) -> str:
    """The text with a capital first letter and one full stop at the end.

    The core's refusal reasons are written as clauses ("this payment is 1000.01
    EGP and a BASIC account can pay at most 1000.00 EGP in one payment"), because
    that is how they read in an HTTP body. In a sentence they need a capital and
    a full stop, and the last one may already have its stop.
    """
    stripped = text.strip()
    if not stripped:
        return ""
    sentence = stripped[0].upper() + stripped[1:]
    return sentence if sentence.endswith((".", "!", "?")) else sentence + "."


def _refusal_reason(payment: Payment) -> str:
    """The reason in words a customer can act on, never the biller's own code."""
    return REFUSAL_REASONS.get(payment.error_code or "", REFUSAL_FALLBACK)


def _render(
    payment: Payment, to: str, channel: ChannelKind, template: Template, body: str
) -> Message:
    return Message(
        to=to,
        template=template,
        body=body,
        channel=channel,
        subject=SUBJECTS[template] if channel is ChannelKind.EMAIL else None,
        reference=payment.reference,
    )


__all__ = [
    "DUAL_CHANNEL_STATES",
    "notice_for",
    "notices_for",
    "payment_completed",
    "payment_failed",
    "payment_processing",
    "payment_refused",
]
