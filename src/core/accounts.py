"""Accounts: registration, sign-in and the verification level.

The schema has held ``customers.password_hash`` and ``customers.level`` since
0001; this module is the only place that writes either.

A password is never stored as itself. It is hashed with scrypt from the standard
library (n=16384, r=8, p=1, 32 bytes) and a random 16-byte salt per account, and
the row keeps the parameters beside the hash, so raising the cost later still
verifies the passwords stored before it. A plain digest, salted or not, is not a
password hash: it is fast to compute, and fast is the whole problem.

No session state lives here. ``authenticate`` checks the password and returns the
customer; what a caller then sends to prove who it is belongs to the HTTP layer,
which has no token scheme yet (docs/api-gaps.md).

A level change is written to the row, logged, and recorded in the audit log: it
is an admin action (US-02), and FR-25 wants every one of those with who, when and
why. The actor is the id the request claimed, because nothing authenticates a
caller yet (docs/api-gaps.md, gap 1), and the audit row says so.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
from uuid import UUID

import psycopg
from psycopg.rows import dict_row

from src.core import audit
from src.core.errors import (
    AlreadyExists,
    DuplicateAccount,
    InvalidCredentials,
    NotFoundError,
    ValidationError,
)
from src.core.types import Agent, Customer, VerificationLevel

logger = logging.getLogger(__name__)

CUSTOMER_COLUMNS = "id, phone, level, blocked, blocked_until, created_at"

# scrypt cost. Memory is roughly 128 * n * r bytes, so 16 MiB per hash here.
SCRYPT_N = 2**14
SCRYPT_R = 8
SCRYPT_P = 1
KEY_BYTES = 32
SALT_BYTES = 16
PASSWORD_SCHEME = "scrypt"
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 256  # scrypt has no limit, but a request body should

# The unique index on customers.phone, from db/migrations/0001_money_core.sql.
# It is named here so the check below says what it means: this collision, and no
# other, is a phone number that is taken. wallets has a unique constraint of its
# own (wallets_owner_uk), and a collision there is our bug, not a taken number.
PHONE_UNIQUE_CONSTRAINT = "customers_phone_key"


def customer_from_row(row: dict) -> Customer:
    return Customer(
        id=row["id"],
        phone=row["phone"],
        level=VerificationLevel(row["level"]),
        blocked=row["blocked"],
        blocked_until=row["blocked_until"],
        created_at=row["created_at"],
    )


def hash_password(password: str) -> str:
    """scrypt with a fresh salt, parameters included in the stored string."""
    salt = os.urandom(SALT_BYTES)
    key = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=KEY_BYTES,
    )
    return f"{PASSWORD_SCHEME}${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt.hex()}${key.hex()}"


def verify_password(password: str, stored: str) -> bool:
    """True when this password produces the stored hash. Never raises on a bad row."""
    try:
        scheme, n, r, p, salt_hex, key_hex = stored.split("$")
        if scheme != PASSWORD_SCHEME:
            return False
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(key_hex)
        key = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=len(expected),
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(key, expected)


def _require_password(password: str) -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValidationError(
            f"a password needs at least {MIN_PASSWORD_LENGTH} characters"
        )
    if len(password) > MAX_PASSWORD_LENGTH:
        raise ValidationError(
            f"a password can be at most {MAX_PASSWORD_LENGTH} characters"
        )


def _open_wallet(cursor: psycopg.Cursor, customer_id: UUID) -> None:
    """The empty wallet a new account is paid into.

    Called inside the same savepoint as the customers row: the account and the
    wallet that belongs to it are written together or not at all, so a fault in
    either leaves no customer that has nowhere to be paid into.
    """
    cursor.execute(
        "INSERT INTO wallets (owner_type, owner_id) VALUES ('CUSTOMER', %s)",
        (customer_id,),
    )


def register(conn: psycopg.Connection, *, phone: str, password: str) -> Customer:
    """One customer at BASIC, with the empty wallet a top-up needs.

    Raises ValidationError for a password outside the range and DuplicateAccount
    for a phone number that is already registered. A duplicate is caught on the
    unique index rather than by a prior SELECT, so two registrations racing for
    one number cannot both win.

    Both rows are written inside one savepoint, and only a collision on the
    phone number is reported as DuplicateAccount. Any other database refusal is
    raised as itself: a wallet that could not be written is our fault, and
    telling the caller their number is taken would send them looking for a
    problem in the one place it is not.
    """
    _require_password(password)
    with conn.transaction():
        try:
            # A savepoint: a duplicate must not poison the caller's transaction.
            with conn.transaction():
                with conn.cursor(row_factory=dict_row) as cursor:
                    cursor.execute(
                        "INSERT INTO customers (phone, password_hash, level) "
                        f"VALUES (%s, %s, %s) RETURNING {CUSTOMER_COLUMNS}",
                        (phone, hash_password(password), VerificationLevel.BASIC.value),
                    )
                    row = cursor.fetchone()
                    _open_wallet(cursor, row["id"])
        except psycopg.errors.UniqueViolation as error:
            if error.diag.constraint_name != PHONE_UNIQUE_CONSTRAINT:
                raise
            raise DuplicateAccount("this phone number is already registered") from error
    return customer_from_row(row)


def register_or_sign_in(
    conn: psycopg.Connection, *, phone: str, password: str
) -> Customer:
    """Register a customer, or hand back the account an earlier copy of the same
    registration already made.

    A registration can arrive twice: a client that sent it again after the
    answer was lost, a form submitted twice, a terminal that echoed a command.
    The second copy has nothing left to do, and refusing it with "this phone
    number is already registered" tells the person their own new account belongs
    to somebody else.

    So when the password proves the number is theirs, the answer is the account
    that is already there. A password that does not match is somebody else's
    number, and that still raises DuplicateAccount.
    """
    try:
        return register(conn, phone=phone, password=password)
    except DuplicateAccount:
        try:
            return authenticate(conn, phone=phone, password=password)
        except InvalidCredentials as error:
            raise DuplicateAccount(
                "this phone number is already registered"
            ) from error


def create_agent(
    conn: psycopg.Connection,
    *,
    name: str,
    phone: str,
    reason: str | None = None,
    actor: audit.Actor | None = None,
) -> Agent:
    """One agent and the AGENT wallet its commission and cash top-ups need.

    US-19 pays an agent a share of every fee and US-05 lets an agent hand cash to
    a customer out of its own wallet. Both need an agents row and a wallet row, and
    until now neither could be created through the API: a demo started with two
    INSERTs in psql.

    One transaction for both rows, so an agent without a wallet - an agent whose
    commission cannot be paid - is not a state this can leave behind.

    Raises AlreadyExists for a phone number that already has an agent.
    """
    with conn.transaction():
        try:
            # A savepoint: a duplicate must not poison the caller's transaction.
            with conn.transaction():
                with conn.cursor(row_factory=dict_row) as cursor:
                    cursor.execute(
                        "INSERT INTO agents (name, phone) VALUES (%s, %s) "
                        "RETURNING id, name, phone, active",
                        (name, phone),
                    )
                    row = cursor.fetchone()
        except psycopg.errors.UniqueViolation as error:
            if error.diag.constraint_name != "agents_phone_key":
                raise
            raise AlreadyExists("an agent with this phone number already exists") from error
        wallet_id = conn.execute(
            "INSERT INTO wallets (owner_type, owner_id) VALUES ('AGENT', %s) RETURNING id",
            (row["id"],),
        ).fetchone()[0]
        audit.record(
            conn,
            actor=actor or audit.Actor.system("create-agent"),
            action="AGENT_CREATED",
            entity_type="AGENT",
            entity_id=row["id"],
            after={
                "name": row["name"],
                "phone": row["phone"],
                "wallet_id": str(wallet_id),
            },
            reason=reason,
        )
    return Agent(
        id=row["id"],
        name=row["name"],
        phone=row["phone"],
        active=row["active"],
        wallet_id=wallet_id,
    )


def authenticate(conn: psycopg.Connection, *, phone: str, password: str) -> Customer:
    """The customer this phone number and password belong to.

    A wrong password and an unknown number answer the same way, so the API cannot
    be used to find out which phone numbers have accounts.

    Raises InvalidCredentials. A blocked account still authenticates: being
    blocked stops payments, not signing in to look at your own balance.
    """
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(
            f"SELECT {CUSTOMER_COLUMNS}, password_hash FROM customers WHERE phone = %s",
            (phone,),
        )
        row = cursor.fetchone()
    if row is None or not verify_password(password, row["password_hash"]):
        raise InvalidCredentials("phone number or password is wrong")
    return customer_from_row(row)


def set_level(
    conn: psycopg.Connection,
    customer_id: UUID,
    level: VerificationLevel,
    *,
    reason: str | None = None,
    actor: audit.Actor | None = None,
) -> Customer:
    """Raise or lower a customer's verification level.

    Idempotent: setting the level a customer already has returns the row
    unchanged, and writes no audit row, because nothing changed and a log full of
    "set it to what it already was" hides the changes that mattered. Raises
    NotFoundError for a customer that does not exist.
    """
    wanted = VerificationLevel(level)
    with conn.transaction():
        with conn.cursor(row_factory=dict_row) as cursor:
            cursor.execute(
                "SELECT level FROM customers WHERE id = %s FOR UPDATE", (customer_id,)
            )
            before = cursor.fetchone()
            if before is None:
                raise NotFoundError(f"no customer {customer_id}")
            cursor.execute(
                f"UPDATE customers SET level = %s WHERE id = %s RETURNING {CUSTOMER_COLUMNS}",
                (wanted.value, customer_id),
            )
            row = cursor.fetchone()
        if before["level"] != row["level"]:
            audit.record(
                conn,
                actor=actor or audit.Actor.system("set-level"),
                action="CUSTOMER_LEVEL_UPDATED",
                entity_type="CUSTOMER",
                entity_id=customer_id,
                before={"level": before["level"]},
                after={"level": row["level"]},
                reason=reason,
            )
    logger.info(
        "customer %s is now %s (%s)", customer_id, row["level"], reason or "no reason given"
    )
    return customer_from_row(row)

def _block_state(row: dict) -> dict:
    """The two columns a block lives in, as an audit row keeps them.

    Both are needed: ``blocked`` is support's switch and ``blocked_until`` is the
    velocity rule's timed block, and a row that recorded only the flag would lose
    when the account was due to pay again.
    """
    until = row["blocked_until"]
    return {
        "blocked": row["blocked"],
        "blocked_until": None if until is None else until.isoformat(),
    }


def block_account(
    conn: psycopg.Connection,
    customer_id: UUID,
    *,
    for_seconds: int | None = None,
    reason: str | None = None,
    actor: audit.Actor | None = None,
) -> Customer:
    """Stop this account paying (FR-21, US-23), and record who did it and why.

    ``for_seconds`` is how long the block lasts; None means until somebody
    unblocks it, which is what support's block is. The two are separate columns
    on purpose: an indefinite block sets ``blocked``, a timed one sets only
    ``blocked_until``. Nothing sweeps the table, because a timed block has to
    lift by itself - the payment path asks whether ``blocked_until`` is still in
    the future, and a flag left switched on would keep the account shut long
    after the ten minutes the brief allows. That is also how the velocity rule
    blocks an account (src/core/fraud.py).

    Idempotent in the same way ``set_level`` is: blocking an account that is
    already blocked with the same end writes nothing and records nothing, because
    a log full of "blocked it again" hides the blocks that mattered.

    Raises NotFoundError for a customer that does not exist.
    """
    if for_seconds is not None and for_seconds <= 0:
        raise ValidationError("a timed block needs a positive number of seconds")
    with conn.transaction():
        with conn.cursor(row_factory=dict_row) as cursor:
            cursor.execute(
                f"SELECT {CUSTOMER_COLUMNS} FROM customers WHERE id = %s FOR UPDATE",
                (customer_id,),
            )
            before = cursor.fetchone()
            if before is None:
                raise NotFoundError(f"no customer {customer_id}")
            cursor.execute(
                "UPDATE customers SET "
                "blocked = CASE WHEN %(seconds)s::int IS NULL THEN true "
                "ELSE blocked END, "
                "blocked_until = CASE WHEN %(seconds)s::int IS NULL THEN NULL "
                "ELSE now() + make_interval(secs => %(seconds)s) END "
                f"WHERE id = %(customer_id)s RETURNING {CUSTOMER_COLUMNS}",
                {"seconds": for_seconds, "customer_id": customer_id},
            )
            row = cursor.fetchone()
        if _block_state(before) != _block_state(row):
            audit.record(
                conn,
                actor=actor or audit.Actor.system("block-account"),
                action="CUSTOMER_BLOCKED",
                entity_type="CUSTOMER",
                entity_id=customer_id,
                before=_block_state(before),
                after=_block_state(row),
                reason=reason,
            )
    logger.info(
        "customer %s is blocked%s (%s)",
        customer_id,
        " until it is unblocked" if for_seconds is None else f" for {for_seconds}s",
        reason or "no reason given",
    )
    return customer_from_row(row)


def unblock_account(
    conn: psycopg.Connection,
    customer_id: UUID,
    *,
    reason: str | None = None,
    actor: audit.Actor | None = None,
) -> Customer:
    """Let this account pay again, and record who said so and why (FR-21, US-23).

    Clears both halves of the block: support's switch and any timed block still
    running, because an "unblocked" account with a ten-minute block still ticking
    is not what support asked for. Idempotent: unblocking an account that is not
    blocked writes no audit row.

    Raises NotFoundError for a customer that does not exist.
    """
    with conn.transaction():
        with conn.cursor(row_factory=dict_row) as cursor:
            cursor.execute(
                f"SELECT {CUSTOMER_COLUMNS} FROM customers WHERE id = %s FOR UPDATE",
                (customer_id,),
            )
            before = cursor.fetchone()
            if before is None:
                raise NotFoundError(f"no customer {customer_id}")
            cursor.execute(
                "UPDATE customers SET blocked = false, blocked_until = NULL "
                f"WHERE id = %s RETURNING {CUSTOMER_COLUMNS}",
                (customer_id,),
            )
            row = cursor.fetchone()
        if _block_state(before) != _block_state(row):
            audit.record(
                conn,
                actor=actor or audit.Actor.system("unblock-account"),
                action="CUSTOMER_UNBLOCKED",
                entity_type="CUSTOMER",
                entity_id=customer_id,
                before=_block_state(before),
                after=_block_state(row),
                reason=reason,
            )
    logger.info("customer %s is unblocked (%s)", customer_id, reason or "no reason given")
    return customer_from_row(row)
