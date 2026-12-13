"""What the system says, rendered per channel.

One template, one function, so the wording lives in one place and the caller only
says which payment it is about and where it goes. The brief's section 3.1 asks
for templates; section 2.7 case 2 asks for the processing message and section
2.2 step 8 for the receipt.
"""

from __future__ import annotations

from src.core.types import Payment
from src.notifications.models import ChannelKind, Message, Template

SUBJECTS = {
    Template.PAYMENT_PROCESSING: "Your PayLink payment is being processed",
    Template.PAYMENT_COMPLETED: "Your PayLink payment is complete",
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


__all__ = ["payment_completed", "payment_processing"]
