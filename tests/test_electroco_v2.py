"""ElectroCo API v2: piastres on the wire and a signed request, contained.

The change is the one docs/requirements.md already records as ambiguity 12
(section 6): "Phase 2 change: ElectroCo v2 (piastres, signed requests) - Money
stays in EGP decimals inside the core. Conversion and signing live only in the
ElectroCo adapter."

So there are three things to prove here, and they are in this order:

1. the adapter speaks v2: amounts go out as integer piastres, every request is
   signed over its exact body bytes, the reply is an envelope, and the adapter
   answers in the same BillResult / PaymentResult / exceptions as every other
   biller, in Decimal EGP;
2. configuration picks the version, and the biller code does not change, so no
   row in the catalogue, no seed and no route moves with it;
3. nothing outside src/billers/ changed: the money core drives the v2 adapter
   through the same calls it makes for v1, and no module outside the integration
   mentions v2 at all.

The failure paths are here too, because they are what the money rules turn on: a
definite refusal must be a REJECTED result (the core releases the hold), and an
answer that cannot be verified must not be an acceptance (the core keeps the
money held and re-queries).
"""

from __future__ import annotations

import ast
import hashlib
import hmac
import json
import time
from decimal import Decimal
from pathlib import Path

import pytest
from conftest import (
    AMOUNT,
    ELECTROCO_FEE,
    ELECTROCO_TOTAL,
    fund_wallet,
    payment_row,
)
from psycopg.types.json import Jsonb

from src.billers import (
    AquaCoBiller,
    BillerOutcome,
    BillerTimeout,
    BillerUnavailable,
    BillRequest,
    ElectroCoBiller,
    PaymentRequest,
    build_all,
    build_biller,
)
from src.billers.electroco_v2 import (
    API_VERSION_ENV,
    SECRET_ENV,
    SIGNATURE_HEADER,
    ElectroCoV2Biller,
    ElectroCoV2Endpoint,
    canonical_body,
    from_piastres,
    sign,
    to_piastres,
)
from src.core import payments
from src.core.types import NewPayment, PaymentState

REPO = Path(__file__).resolve().parent.parent
SECRET = "electroco-v2-test-secret"
BLOCKED_CODE = "ELECTROCO_V2_METER_BLOCKED"


def payment(reference: str = "PAYLINK-0001", amount: str = "250.00") -> PaymentRequest:
    return PaymentRequest(
        reference=reference, account="EL-100010", amount=Decimal(amount)
    )


def v2(**kwargs) -> ElectroCoV2Biller:
    """A v2 adapter on a secret the test knows, so it can check the signature."""
    kwargs.setdefault("secret", SECRET)
    return ElectroCoV2Biller(**kwargs)


def signature_of(secret: str, body: bytes) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


# --- the adapter on its own: success ----------------------------------------


def test_v2_inquiry_answers_the_same_bill_in_egp_as_v1():
    """The customer sees pounds. The piastres stop at the adapter's edge."""
    bill = v2().inquiry(BillRequest(account="EL-100010"))

    assert bill.amount == ElectroCoBiller.bill_amount("EL-100010") == Decimal("260.00")
    assert bill.currency == "EGP"
    assert bill.biller == "ELECTROCO"
    assert bill.raw["api_version"] == "v2"


def test_v2_pay_is_accepted_and_repeating_it_returns_the_same_answer():
    biller = v2()

    first = biller.pay(payment())
    second = biller.pay(payment())

    assert first.outcome is BillerOutcome.ACCEPTED
    assert first.amount == Decimal("250.00")
    assert first.biller_reference
    assert second.biller_reference == first.biller_reference


def test_v2_check_status_knows_a_reference_it_accepted():
    biller = v2()
    accepted = biller.pay(payment())

    status = biller.check_status(accepted.reference)

    assert status.outcome is BillerOutcome.ACCEPTED
    assert status.biller_reference == accepted.biller_reference


# --- the adapter on its own: the wire actually changed ----------------------


def test_v2_sends_the_amount_in_whole_piastres_and_never_in_pounds():
    endpoint = ElectroCoV2Endpoint(secret=SECRET)
    biller = v2(endpoint=endpoint)

    biller.pay(payment(amount="250.07"))

    body = endpoint.last_request["body"]
    payload = json.loads(body)
    assert payload["amount_piastres"] == 25007
    assert isinstance(payload["amount_piastres"], int)
    # v1's field names are gone: a pound amount would be the leak this change
    # exists to prevent, so the body must not carry one at all.
    assert "amount" not in payload
    assert payload["meter"] == "EL-100010"


def test_v2_signs_the_exact_body_it_sends():
    endpoint = ElectroCoV2Endpoint(secret=SECRET)
    biller = v2(endpoint=endpoint)

    biller.pay(payment())

    request = endpoint.last_request
    assert request["headers"][SIGNATURE_HEADER] == signature_of(SECRET, request["body"])


def test_v2_reads_the_bill_out_of_the_reply_envelope():
    endpoint = ElectroCoV2Endpoint(secret=SECRET)
    biller = v2(endpoint=endpoint)

    bill = biller.inquiry(BillRequest(account="EL-100010"))

    # The reply carried piastres; the result is pounds, to the piastre.
    assert json.loads(endpoint.last_reply)["data"]["amount_piastres"] == 26000
    assert bill.amount == Decimal("260.00")


@pytest.mark.parametrize(
    ("pounds", "piastres"),
    [
        ("0.01", 1),
        ("0.29", 29),
        ("250.00", 25000),
        ("250.07", 25007),
        ("10000.00", 1000000),
    ],
)
def test_piastre_conversion_is_exact_and_reversible(pounds, piastres):
    assert to_piastres(Decimal(pounds)) == piastres
    assert from_piastres(piastres) == Decimal(pounds)


def test_piastre_conversion_refuses_a_float():
    """Money is an exact Decimal in this project; a float never gets in."""
    with pytest.raises(TypeError):
        to_piastres(250.0)


# --- the adapter on its own: failure paths ---------------------------------


def test_v2_a_refusal_is_a_definite_rejection_with_the_billers_code():
    result = v2(mode="refuse").pay(payment())

    assert result.outcome is BillerOutcome.REJECTED
    assert result.error_code == BLOCKED_CODE
    assert result.error_message
    assert result.biller_reference is None


def test_the_biller_refuses_a_request_it_cannot_verify():
    """The signature is the gate: ElectroCo will not act on a body it cannot check."""
    endpoint = ElectroCoV2Endpoint(secret=SECRET)
    body = canonical_body({"meter": "EL-100010", "reference": "PAYLINK-0001"})

    status_code, headers, reply = endpoint.handle(
        "/v2/payments",
        {SIGNATURE_HEADER: sign("not-the-billers-secret", body)},
        body,
    )

    assert status_code == 401
    assert json.loads(reply)["error"]["code"] == "ELECTROCO_V2_SIGNATURE_INVALID"
    assert headers[SIGNATURE_HEADER] == signature_of(SECRET, reply)


def test_v2_a_client_whose_secret_is_wrong_does_not_get_an_acceptance():
    """It cannot verify the reply either, so the outcome is unknown, not accepted."""
    biller = ElectroCoV2Biller(
        secret="the-wrong-secret", endpoint=ElectroCoV2Endpoint(secret=SECRET)
    )

    with pytest.raises(BillerUnavailable):
        biller.pay(payment())


def test_v2_an_answer_that_cannot_be_verified_is_not_an_acceptance():
    """A reply signed by someone else may be a fake: the outcome is unknown.

    BillerUnavailable is what the core turns into Unknown with the money still
    held, which is the only safe reading of a reply nobody can vouch for.
    """
    with pytest.raises(BillerUnavailable):
        v2(mode="tamper").pay(payment())


def test_v2_slow_mode_gives_up_at_the_deadline():
    biller = v2(mode="slow", slow_delay_seconds=5.0)
    started = time.monotonic()

    with pytest.raises(BillerTimeout):
        biller.pay(payment(), deadline_seconds=0.05)

    assert time.monotonic() - started < 1.0


def test_v2_slow_mode_answers_when_the_deadline_is_long_enough():
    result = v2(mode="slow", slow_delay_seconds=0.05).pay(payment(), deadline_seconds=5.0)

    assert result.outcome is BillerOutcome.ACCEPTED


def test_v2_reports_not_found_for_a_reference_it_never_saw():
    result = v2().check_status("PAYLINK-0002")

    assert result.outcome is BillerOutcome.NOT_FOUND
    assert result.error_code == "ELECTROCO_V2_UNKNOWN_REFERENCE"


# --- configuration chooses the version, the biller code does not change -----


def test_the_v2_adapter_is_electroco_not_a_second_biller():
    """Same code, same name: no catalogue row, no seed and no route moves."""
    assert ElectroCoV2Biller.code == ElectroCoBiller.code == "ELECTROCO"
    assert ElectroCoV2Biller.name == ElectroCoBiller.name


def test_without_configuration_electroco_is_still_v1(monkeypatch):
    monkeypatch.delenv(API_VERSION_ENV, raising=False)

    assert isinstance(build_biller("electroco"), ElectroCoBiller)
    assert isinstance(build_all()["ELECTROCO"], ElectroCoBiller)


def test_configuration_switches_electroco_to_v2_and_leaves_the_others_alone(
    monkeypatch,
):
    monkeypatch.setenv(API_VERSION_ENV, "v2")

    assert isinstance(build_biller("ELECTROCO"), ElectroCoV2Biller)
    assert isinstance(build_all()["ELECTROCO"], ElectroCoV2Biller)
    assert isinstance(build_all()["AQUACO"], AquaCoBiller)


def test_an_unknown_api_version_is_refused_rather_than_guessed(monkeypatch):
    monkeypatch.setenv(API_VERSION_ENV, "v3")

    with pytest.raises(ValueError):
        build_biller("electroco")


def test_the_secret_comes_from_the_environment_when_none_is_passed(monkeypatch):
    monkeypatch.setenv(SECRET_ENV, SECRET)
    endpoint = ElectroCoV2Endpoint(secret=SECRET)

    ElectroCoV2Biller(endpoint=endpoint).pay(payment())

    request = endpoint.last_request
    assert request["headers"][SIGNATURE_HEADER] == signature_of(SECRET, request["body"])


# --- the core drives it without knowing any of that ------------------------

ELECTROCO_ACCOUNT = "EL-100010"


def new_payment(seeded, **overrides) -> NewPayment:
    fields = {
        "customer_id": seeded.customer_id,
        "service_id": seeded.electroco_service_id,
        "amount": AMOUNT,
        "account": ELECTROCO_ACCOUNT,
        "idempotency_key": "key-electroco-v2-1",
        "request_hash": "hash-electroco-v2-1",
        "agent_id": seeded.agent_id,
    }
    fields.update(overrides)
    return NewPayment(**fields)


def test_a_v2_payment_completes_through_the_unchanged_core(conn, seeded, ledger):
    fund_wallet(conn, seeded.customer_wallet, ELECTROCO_TOTAL)

    payment = payments.pay_bill(conn, new_payment(seeded), v2())

    assert payment.state is PaymentState.COMPLETED
    assert payment.amount == AMOUNT
    assert ledger(seeded.customer_wallet, "HELD") == Decimal("0.00")
    assert ledger(seeded.customer_wallet, "AVAILABLE") == Decimal("0.00")
    assert ledger(seeded.platform_wallet, "AVAILABLE") == ELECTROCO_FEE
    assert payment_row(conn, payment.id)["biller_reference"]


def test_a_v2_refusal_releases_the_hold_through_the_unchanged_core(conn, seeded, ledger):
    fund_wallet(conn, seeded.customer_wallet, ELECTROCO_TOTAL)

    payment = payments.pay_bill(conn, new_payment(seeded), v2(mode="refuse"))

    assert payment.state is PaymentState.REFUNDED
    assert payment_row(conn, payment.id)["error_code"] == BLOCKED_CODE
    assert ledger(seeded.customer_wallet, "AVAILABLE") == ELECTROCO_TOTAL
    assert ledger(seeded.customer_wallet, "HELD") == Decimal("0.00")


def test_the_seeded_electroco_service_is_the_one_v2_pays(conn, seeded):
    """The database was not touched: same ELECTROCO row, same electricity service."""
    row = conn.execute(
        "SELECT b.code, b.protocol FROM biller_services s "
        "JOIN billers b ON b.id = s.biller_id WHERE s.id = %s",
        (seeded.electroco_service_id,),
    ).fetchone()

    assert row == ("ELECTROCO", "REST_JSON")


def test_the_catalogue_still_offers_one_electroco(conn, seeded):
    from src.catalogue import billers_with_services

    codes = [biller.code for biller in billers_with_services(conn)]

    assert codes.count("ELECTROCO") == 1


def test_the_fee_rule_did_not_move(conn, seeded):
    """The price of an electricity payment is still the seeded FIXED 2.50."""
    rule = conn.execute(
        "SELECT kind, params FROM fee_rules WHERE service_id = %s",
        (seeded.electroco_service_id,),
    ).fetchone()

    assert rule[0] == "FIXED"
    assert Jsonb(rule[1]).obj["fee"] == "2.50"


# --- and nothing else had to change ----------------------------------------


def test_only_the_integration_and_one_registry_line_mention_v2():
    """The change request's evidence: the file list, from the source tree."""
    touched = {
        path.relative_to(REPO).as_posix()
        for path in (REPO / "src").rglob("*.py")
        if "electroco_v2" in path.name or "electroco_v2" in path.read_text()
    }

    assert touched == {"src/billers/electroco_v2.py", "src/billers/registry.py"}


def test_the_money_core_does_not_import_the_v2_adapter():
    imports = _imports_by_module(REPO / "src" / "core")

    assert _offenders(imports, {"src.billers.electroco_v2"}) == {}


def test_the_api_layer_does_not_import_the_v2_adapter():
    imports = _imports_by_module(REPO / "src" / "api")
    nested = _imports_by_module(REPO / "src" / "api" / "routers")
    imports.update({f"routers/{name}": modules for name, modules in nested.items()})

    assert _offenders(imports, {"src.billers.electroco_v2"}) == {}


def test_the_v2_adapter_never_imports_the_money_core():
    core = {f"src.core.{path.stem}" for path in (REPO / "src" / "core").glob("*.py")}
    adapter = {
        "electroco_v2.py": _modules_of(REPO / "src" / "billers" / "electroco_v2.py")
    }

    assert _offenders(adapter, core) == {}


def _imports_by_module(directory: Path) -> dict[str, set[str]]:
    return {path.name: _modules_of(path) for path in sorted(directory.glob("*.py"))}


def _modules_of(path: Path) -> set[str]:
    modules: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
        elif isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
    return modules


def _offenders(imports: dict[str, set[str]], banned: set[str]) -> dict[str, list[str]]:
    return {
        name: sorted(modules & banned)
        for name, modules in imports.items()
        if modules & banned
    }
