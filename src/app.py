"""The HTTP application: the routers, and the one error mapping they share.

Every route is a thin call into an existing service function. What a payment
costs, when money moves and which state a payment may move to are all decided in
src/core; nothing here decides any of it.
"""

from contextlib import asynccontextmanager

from fastapi import FastAPI

from src.api import errors
from src.api.callback_delivery import CallbackDispatcher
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
understood and refused (insufficient funds, a blocked account, a payment over a
limit or too fast to be allowed, an illegal state change, an idempotency key
reused for a different body), 500 for a configuration fault such as a fee rule
that prices nothing, and 503/504 when a biller cannot be reached in time.
"""


@asynccontextmanager
async def lifespan(app: FastAPI):
    """The app's own background work: delivering the asynchronous billers' callbacks.

    An asynchronous biller answers a payment later, through its callback route.
    Nothing used to deliver that answer, so a TopUpNet payment stayed
    SentToBiller until a person posted a signed body. The dispatcher is the
    biller's side of that exchange, and it lives here because this is the process
    that serves the route it posts to. Started from the lifespan, so it runs under
    uvicorn as well as in a test that enters the app.
    """
    dispatcher = CallbackDispatcher()
    dispatcher.start()
    try:
        yield
    finally:
        dispatcher.stop()


app = FastAPI(
    title="PayLink API",
    version="1.0.0",
    description=DESCRIPTION,
    lifespan=lifespan,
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
