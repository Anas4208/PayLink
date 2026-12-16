"""Registration, sign-in and the verification level.

The rules these tests fix: a new customer is Basic with an empty wallet, a phone
number registers once, a password is stored as a hash and never as itself, and a
level change is written where the payment path will read it.
"""

from __future__ import annotations

import psycopg
import pytest
from conftest import Seeded

from src.core import accounts
from src.core.accounts import (
    authenticate,
    register,
    register_or_sign_in,
    set_level,
    verify_password,
)
from src.core.errors import (
    DuplicateAccount,
    InvalidCredentials,
    NotFoundError,
    ValidationError,
)
from src.core.types import VerificationLevel

PHONE = "+201000000099"
PASSWORD = "a-real-password"


def test_register_creates_a_basic_customer_with_a_wallet(conn):
    customer = register(conn, phone=PHONE, password=PASSWORD)

    assert customer.level is VerificationLevel.BASIC
    assert customer.blocked is False
    wallet = conn.execute(
        "SELECT owner_type FROM wallets WHERE owner_id = %s", (customer.id,)
    ).fetchall()
    assert wallet == [("CUSTOMER",)]


def test_the_same_phone_number_registers_once(conn):
    register(conn, phone=PHONE, password=PASSWORD)

    with pytest.raises(DuplicateAccount):
        register(conn, phone=PHONE, password="another-password")
    assert conn.execute("SELECT count(*) FROM customers").fetchone()[0] == 1


def test_the_password_is_stored_as_a_hash_and_verifies(conn):
    customer = register(conn, phone=PHONE, password=PASSWORD)

    stored = conn.execute(
        "SELECT password_hash FROM customers WHERE id = %s", (customer.id,)
    ).fetchone()[0]
    assert PASSWORD not in stored
    assert stored.startswith("scrypt$")
    assert verify_password(PASSWORD, stored) is True
    assert verify_password("wrong", stored) is False


def test_two_customers_with_the_same_password_get_different_hashes(conn):
    """A salt per account, so one leaked hash says nothing about the next."""
    first = register(conn, phone=PHONE, password=PASSWORD)
    second = register(conn, phone="+201000000098", password=PASSWORD)

    hashes = {
        conn.execute("SELECT password_hash FROM customers WHERE id = %s", (customer_id,)).fetchone()[0]
        for customer_id in (first.id, second.id)
    }
    assert len(hashes) == 2


def test_a_short_password_is_refused(conn):
    with pytest.raises(ValidationError):
        register(conn, phone=PHONE, password="short")


def test_authenticate_accepts_the_right_password(conn):
    registered = register(conn, phone=PHONE, password=PASSWORD)

    assert authenticate(conn, phone=PHONE, password=PASSWORD).id == registered.id


def test_authenticate_refuses_a_wrong_password(conn):
    register(conn, phone=PHONE, password=PASSWORD)

    with pytest.raises(InvalidCredentials):
        authenticate(conn, phone=PHONE, password="not-the-password")


def test_authenticate_refuses_an_unknown_phone(conn):
    with pytest.raises(InvalidCredentials):
        authenticate(conn, phone="+201000000097", password=PASSWORD)


def test_set_level_raises_the_level_where_the_payment_path_reads_it(conn, seeded: Seeded):
    upgraded = set_level(conn, seeded.customer_id, VerificationLevel.VERIFIED, reason="documents checked")

    assert upgraded.level is VerificationLevel.VERIFIED
    assert conn.execute(
        "SELECT level FROM customers WHERE id = %s", (seeded.customer_id,)
    ).fetchone()[0] == "VERIFIED"


def test_set_level_to_the_same_level_changes_nothing(conn, seeded: Seeded):
    again = set_level(conn, seeded.customer_id, VerificationLevel.BASIC)

    assert again.level is VerificationLevel.BASIC


def test_set_level_on_an_unknown_customer_is_not_found(conn, seeded: Seeded):
    with pytest.raises(NotFoundError):
        set_level(conn, seeded.agent_id, VerificationLevel.VERIFIED)


def test_register_or_sign_in_returns_the_account_the_first_copy_made(conn):
    """A registration that arrives twice is one account, not a refusal."""
    first = register_or_sign_in(conn, phone=PHONE, password=PASSWORD)
    again = register_or_sign_in(conn, phone=PHONE, password=PASSWORD)

    assert again.id == first.id
    assert conn.execute("SELECT count(*) FROM customers").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM wallets").fetchone()[0] == 1


def test_register_or_sign_in_refuses_another_password_for_the_same_phone(conn):
    """The password is what separates "my own second copy" from "someone else"."""
    register_or_sign_in(conn, phone=PHONE, password=PASSWORD)

    with pytest.raises(DuplicateAccount):
        register_or_sign_in(conn, phone=PHONE, password="another-password")
    assert conn.execute("SELECT count(*) FROM customers").fetchone()[0] == 1


def test_a_wallet_that_cannot_be_written_takes_the_customer_row_with_it(conn, monkeypatch):
    """One savepoint for both rows: no customer without the wallet it is paid into.

    A wallet collision is not a taken phone number either, so it is raised as
    itself instead of being reported as DuplicateAccount.
    """

    def refuse(cursor, customer_id):
        raise psycopg.errors.UniqueViolation(
            'duplicate key value violates unique constraint "wallets_owner_uk"'
        )

    monkeypatch.setattr(accounts, "_open_wallet", refuse)

    with pytest.raises(psycopg.errors.UniqueViolation):
        register(conn, phone=PHONE, password=PASSWORD)

    assert conn.execute("SELECT count(*) FROM customers").fetchone()[0] == 0
