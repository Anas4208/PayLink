"""The HTTP application: the routers, and the one error mapping they share.

Every route is a thin call into an existing service function. What a payment
costs, when money moves and which state a payment may move to are all decided in
src/core; nothing here decides any of it.
"""

from fastapi import FastAPI

from src.api import errors
from src.api.callbacks import router as callbacks_router
from src.api.routers import (
    admin,
    agents,
    billers,
    customers,
    fees,
    notifications,
    ops,
    payments,
    reconciliation,
    wallets,
)

DESCRIPTION = """\
PayLink bills and wallets. Money is an exact decimal EGP amount, sent and
returned as a two-decimal string, never as a JSON float.

Errors answer with `{"error": code, "detail": message}`: 400 for a request that
is wrong, 404 for something that does not exist, 409 for a request that is
understood and refused (insufficient funds, a blocked account, an illegal state
change, an idempotency key reused for a different body), 500 for a configuration
fault such as a fee rule that prices nothing, and 503/504 when a biller cannot be
reached in time.
"""

app = FastAPI(
    title="PayLink API",
    version="1.0.0",
    description=DESCRIPTION,
)

errors.install(app)

app.include_router(callbacks_router)
app.include_router(customers.router)
app.include_router(agents.router)
app.include_router(payments.router)
app.include_router(ops.router)
app.include_router(wallets.router)
app.include_router(fees.router)
app.include_router(billers.router)
app.include_router(admin.router)
app.include_router(reconciliation.router)
app.include_router(notifications.router)

@app.get("/health", tags=["health"])
def health() -> dict[str, str]:
    """Liveness only: it does not touch the database or a biller."""
    return {"status": "UP"}
