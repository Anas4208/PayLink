"""Which refusal becomes which status code.

The money core raises its own exceptions and says nothing about HTTP
(src/core/errors.py says so). This module is the one place that decides, so a
client sees the same answer whichever route it reached:

    400  the request itself is wrong          ValidationError
    404  no such payment, service or wallet   NotFoundError
    409  the request is understood and refused:
         insufficient funds, a blocked account, a payment over a limit or too
         many in a minute, an illegal transition, an idempotency key reused for
         a different body, a code already taken
    500  our fault, not the client's:
         a fee rule that prices nothing (FeeRuleError), the database,
         a missing DATABASE_URL
    503/504  the biller is unreachable / too slow

Every body is ``{"error": code, "detail": message}`` so a client can branch on
``error`` and show ``detail`` to a person.
"""

from __future__ import annotations

import logging

import psycopg
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from src.billers.interface import BillerTimeout, BillerUnavailable
from src.core.db import DatabaseNotConfigured
from src.core.errors import (
    AccountBlocked,
    AlreadyExists,
    AmountMismatch,
    BillerNotConfigured,
    CoreError,
    DuplicateAccount,
    IdempotencyConflict,
    InsufficientFunds,
    InvalidCredentials,
    InvalidTransition,
    LimitExceeded,
    NotFoundError,
    ReferenceExhausted,
    VelocityExceeded,
)
from src.core.errors import (
    ValidationError as CoreValidationError,
)
from src.core.fees import FeeRuleError

logger = logging.getLogger(__name__)

# One entry per CoreError subclass: the status and the code a client branches on.
CORE_ERRORS: dict[type[CoreError], tuple[int, str]] = {
    CoreValidationError: (400, "invalid_request"),
    NotFoundError: (404, "not_found"),
    IdempotencyConflict: (409, "idempotency_conflict"),
    InsufficientFunds: (409, "insufficient_funds"),
    AccountBlocked: (409, "account_blocked"),
    DuplicateAccount: (409, "phone_taken"),
    AlreadyExists: (409, "already_exists"),
    AmountMismatch: (409, "amount_mismatch"),
    InvalidCredentials: (401, "invalid_credentials"),
    InvalidTransition: (409, "invalid_transition"),
    LimitExceeded: (409, "limit_exceeded"),
    VelocityExceeded: (409, "velocity_exceeded"),
    ReferenceExhausted: (503, "reference_exhausted"),
    BillerNotConfigured: (500, "biller_not_configured"),
}


def error_body(code: str, detail: object) -> dict:
    return {"error": code, "detail": detail}


def _answer(status_code: int, code: str, detail: object) -> JSONResponse:
    return JSONResponse(status_code=status_code, content=error_body(code, detail))


def _status_for(error: CoreError) -> tuple[int, str]:
    """The first class in the error's own MRO that has an entry."""
    for cls in type(error).__mro__:
        if cls in CORE_ERRORS:
            return CORE_ERRORS[cls]
    return 500, "internal_error"


def code_of(error: CoreError) -> str:
    """The code a client branches on, for a caller that is not writing a response.

    The refusal notice a customer is sent (src/api/routers/payments.py) names the
    same code the HTTP answer would, so a message and the status that goes with
    it cannot drift apart.
    """
    return _status_for(error)[1]


async def core_error_handler(request: Request, error: CoreError) -> JSONResponse:
    status_code, code = _status_for(error)
    if status_code >= 500:
        logger.exception("the money core refused a request with %s", type(error).__name__)
    return _answer(status_code, code, str(error))


async def fee_rule_handler(request: Request, error: FeeRuleError) -> JSONResponse:
    """A fee rule that prices nothing is a configuration fault: nobody is charged."""
    logger.exception("fee configuration refused a request")
    return _answer(500, "fee_configuration", str(error))


async def biller_timeout_handler(request: Request, error: BillerTimeout) -> JSONResponse:
    return _answer(504, "biller_timeout", str(error))


async def biller_unavailable_handler(
    request: Request, error: BillerUnavailable
) -> JSONResponse:
    return _answer(503, "biller_unavailable", str(error))


async def database_error_handler(request: Request, error: psycopg.Error) -> JSONResponse:
    """The database is our problem, and its own words are not for the client."""
    logger.exception("the database refused a request")
    return _answer(500, "database_unavailable", "the database is unavailable")


async def database_not_configured_handler(
    request: Request, error: DatabaseNotConfigured
) -> JSONResponse:
    logger.error("DATABASE_URL is not set")
    return _answer(500, "database_unavailable", "the database is not configured")


async def validation_error_handler(
    request: Request, error: RequestValidationError
) -> JSONResponse:
    """A body or header that does not fit the model is a bad request, not a 422.

    FastAPI's default 422 is a schema answer; the contract here is one status
    family per kind of fault, so a client sees 400 for anything it sent wrong.
    """
    problems = [
        {
            "field": ".".join(str(part) for part in item.get("loc", ())),
            "message": item.get("msg", "invalid"),
        }
        for item in error.errors()
    ]
    return _answer(400, "invalid_request", problems)


def install(app: FastAPI) -> None:
    """Wire every handler onto one app. Called once, from src/app.py."""
    app.add_exception_handler(CoreError, core_error_handler)
    app.add_exception_handler(FeeRuleError, fee_rule_handler)
    app.add_exception_handler(BillerTimeout, biller_timeout_handler)
    app.add_exception_handler(BillerUnavailable, biller_unavailable_handler)
    app.add_exception_handler(psycopg.Error, database_error_handler)
    app.add_exception_handler(DatabaseNotConfigured, database_not_configured_handler)
    app.add_exception_handler(RequestValidationError, validation_error_handler)
