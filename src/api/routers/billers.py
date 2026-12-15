"""The biller catalogue and live inquiry.

The catalogue is the adapter registry, which is the list the app can actually
talk to: a biller code that is not in it cannot be paid, so it is not offered.
The rows in the billers table are what the database holds; nothing in the
service layer reads them, so the services, their required fields and their min
and max amounts are not on this endpoint (docs/api-gaps.md, gap 5).
"""

from __future__ import annotations

from fastapi import APIRouter

from src.api.schemas import BillerOut, BillOut, InquiryIn
from src.billers.models import BillRequest
from src.billers.registry import BILLER_CLASSES, build_biller
from src.core.errors import NotFoundError

router = APIRouter(prefix="/billers", tags=["billers"])


@router.get("", response_model=list[BillerOut])
def catalogue() -> list[BillerOut]:
    """Every biller the app can talk to, by code."""
    return [
        BillerOut(code=code, name=biller_class.name)
        for code, biller_class in sorted(BILLER_CLASSES.items())
    ]


@router.post("/{code}/inquiry", response_model=BillOut)
def inquiry(code: str, payload: InquiryIn) -> BillOut:
    """Ask one biller what is owed for one account (US-09).

    ``amount`` is null when the biller has no live inquiry and the customer must
    type the amount, which is a real answer and not an error.
    """
    try:
        biller = build_biller(code)
    except KeyError as error:
        raise NotFoundError(f"no biller {code!r}") from error
    return BillOut.model_validate(
        biller.inquiry(BillRequest(account=payload.account, amount=payload.amount))
    )
