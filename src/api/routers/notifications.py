"""What the notifier did with the messages it was given.

The notifier keeps its record in the process that queued the message
(src/notifications/service.py), so this is a view of this process's deliveries,
not of a table: a second worker's deliveries are not in it. That is a gap in the
service layer, not a choice here (docs/api-gaps.md, gap 9).
"""

from __future__ import annotations

from fastapi import APIRouter, Query

from src.api.schemas import DeliveryOut
from src.notifications.service import default_notifier

router = APIRouter(prefix="/notifications", tags=["notifications"])


@router.get("/deliveries", response_model=list[DeliveryOut])
def deliveries(
    limit: int = Query(default=50, ge=1, le=500)
) -> list[DeliveryOut]:
    """The most recent deliveries, oldest first, with undelivered ones included.

    An undelivered message is the interesting one: it means a provider gave up
    after its retries, which is hard case 5.
    """
    recent = default_notifier().deliveries[-limit:]
    return [
        DeliveryOut(
            template=delivery.message.template,
            channel=delivery.message.channel,
            to=delivery.message.to,
            status=delivery.status,
            attempts=delivery.attempts,
            last_error=delivery.last_error,
            reference=delivery.message.reference,
            body=delivery.message.body,
            at=delivery.at,
        )
        for delivery in recent
    ]
