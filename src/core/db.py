"""Where the app finds its database.

One place reads DATABASE_URL so the API layer and the money core cannot
disagree about which database they are talking to. Where that variable is set
is still open (docs/design/money-core-schema-proposal.md, open point 1), so
this reads it and fails loudly rather than defaulting to a guess.
"""

from __future__ import annotations

import os
from collections.abc import Iterator

import psycopg

DATABASE_URL_ENV = "DATABASE_URL"


class DatabaseNotConfigured(RuntimeError):
    """DATABASE_URL is not set."""


def database_url() -> str:
    url = os.environ.get(DATABASE_URL_ENV, "").strip()
    if not url:
        raise DatabaseNotConfigured(f"{DATABASE_URL_ENV} is not set")
    return url


def connect() -> psycopg.Connection:
    return psycopg.connect(database_url())


def get_connection() -> Iterator[psycopg.Connection]:
    """One connection for the caller, closed when the block ends."""
    with connect() as connection:
        yield connection
