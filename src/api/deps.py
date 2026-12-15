"""What every route needs from the app, and nothing else.

Two things only: a database connection, and the promise that a route is allowed
to block on it.

The routes are plain ``def``, not ``async def``: psycopg is synchronous, and a
synchronous call inside an ``async def`` would block the event loop for every
other request. FastAPI runs a ``def`` route in its threadpool, so one slow query
costs one worker thread and no one else waits.
"""

from __future__ import annotations

from collections.abc import Iterator

import psycopg
from fastapi import Depends

from src.core.db import connect


def connection() -> Iterator[psycopg.Connection]:
    """One connection for the request, committed when the route returns.

    The core's own functions open their transactions (``with conn.transaction()``),
    so the route must not wrap them: this connection only commits what they did.
    """
    with connect() as conn:
        yield conn


def autocommit_connection() -> Iterator[psycopg.Connection]:
    """For the polling pass, which needs one transaction per payment.

    ``poll_due`` refuses a connection that is not in autocommit mode, because on
    one that is, its per-payment ``conn.transaction()`` would only be a savepoint
    and the pass would never commit.
    """
    with connect(autocommit=True) as conn:
        yield conn


Connection = Depends(connection)
AutocommitConnection = Depends(autocommit_connection)
