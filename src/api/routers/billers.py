"""The biller catalogue and live inquiry.

The catalogue is the database's answer (src/catalogue.py): every active biller
with its active services, the input each service needs and the range it accepts.
Whether an adapter exists for a code is not a database fact, so it is asked of the
registry and marked on the row: a biller with no adapter is listed and shown as
unpayable rather than hidden, because hiding it would hide a configuration fault.
"""

from __future__ import annotations

import psycopg
from fastapi import APIRouter

from src.api.deps import Connection
from src.api.schemas import BillerOut, BillOut, InquiryIn
from src.billers.models import BillRequest
from src.billers.registry import BILLER_CLASSES, build_biller
from src.catalogue import billers_with_services
from src.core.errors import NotFoundError

router = APIRouter(prefix="/billers", tags=["billers"])


@router.get("", response_model=list[BillerOut])
def catalogue(conn: psycopg.Connection = Connection) -> list[BillerOut]:
    """Every active biller with its active services (US-08)."""
    return [
        BillerOut(
            code=biller.code,
            name=biller.name,
            protocol=biller.protocol,
            services=biller.services,
            adapter=biller.code in BILLER_CLASSES,
        )
        for biller in billers_with_services(conn)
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
