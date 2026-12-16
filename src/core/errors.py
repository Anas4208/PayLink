"""Refusals the money core raises.

Each one maps to an HTTP status in the API layer; that mapping lives with the
API, not here.
"""

from __future__ import annotations


class CoreError(Exception):
    """Base for every refusal the core raises."""


class ValidationError(CoreError):
    """Amount outside the range, inactive biller."""


class NotFoundError(CoreError):
    """No such payment, service or wallet."""


class IdempotencyConflict(CoreError):
    """Same key, different request body."""


class InsufficientFunds(CoreError):
    """Available balance below the total."""


class InvalidTransition(CoreError):
    """The event is not allowed from this state."""


class DuplicateAccount(CoreError):
    """That phone number already has an account."""


class InvalidCredentials(CoreError):
    """The phone number and the password do not match an account."""


class AccountBlocked(CoreError):
    """Blocked, or blocked_until in the future."""


class LimitExceeded(CoreError):
    """Single-payment or daily limit."""


class ReferenceExhausted(CoreError):
    """Every generated reference was already taken. Never reuse one."""


class BillerNotConfigured(CoreError):
    """A billers row names a code no adapter implements.

    A configuration fault like a missing fee rule: nothing a customer sends can
    produce one, so it is not their mistake.
    """


class AlreadyExists(CoreError):
    """A row with that key is already there.

    Separate from ValidationError because the request is well formed and the
    answer is "that one is taken", which a client shows differently from "that
    one is wrong".
    """


class AmountMismatch(CoreError):
    """The biller answered with an amount that is not the payment's.

    A callback that carries the wrong amount is stored as amount_mismatch and
    applied to nothing; a support operator recording the same answer by hand is
    refused with this, so both paths settle on an amount somebody verified.
    """
