"""What a fee pays an agent, for one fee amount (US-19)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query

from src.api.schemas import CommissionOut, NonNegativeMoney
from src.core.fees import commission_for

router = APIRouter(prefix="/fees", tags=["fees"])


@router.get("/commission", response_model=CommissionOut)
def commission(
    fee: Annotated[
        NonNegativeMoney, Query(description="The service fee, as a decimal string")
    ],
) -> CommissionOut:
    """40% of the fee. The rate and the rounding live in the fee engine.

    ``fee`` is annotated, not defaulted, so the Money rules (two decimals, no
    float) are applied to the query parameter itself and a bad value is a 400
    rather than a failure inside the route. It is not negative: a promoted
    payment really does have a 0.00 fee, and 0.00 earns 0.00, but no fee below
    zero exists, so a negative one is refused instead of answered with a negative
    commission.
    """
    return CommissionOut(fee=fee, commission=commission_for(fee))
