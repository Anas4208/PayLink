"""Hard case 8: adding a biller is a new integration plus configuration.

Brief section 2.7 case 8: "A new biller must be added -> Only a new integration
and configuration are added; existing modules are unchanged."

The new biller is the brief's own fourth one (section 2.4): NetCo, internet
bills, daily batch CSV. There is no live inquiry, PayLink uploads a file of
payments once a day, and the result arrives in a file the next morning. None of
that reaches the money core: it sees PENDING and re-queries, exactly as it does
for TopUpNet.
"""

from __future__ import annotations

import ast
import csv
from decimal import Decimal
from pathlib import Path

import pytest
from conftest import (
    AMOUNT,
    fund_wallet,
    payment_row,
    payment_state,
    set_next_check,
)
from psycopg.types.json import Jsonb

from src.billers import build_all, build_biller
from src.billers.models import BillerOutcome, BillRequest, PaymentRequest
from src.core import payments, polling
from src.core.types import NewPayment, PaymentState

REPO = Path(__file__).resolve().parent.parent
FEE = Decimal("2.50")  # internet: fixed, brief section 2.6
NETCO_TOTAL = AMOUNT + FEE


@pytest.fixture()
def batch_dir(tmp_path, monkeypatch) -> Path:
    monkeypatch.setenv("PAYLINK_NETCO_BATCH_DIR", str(tmp_path))
    return tmp_path


@pytest.fixture()
def netco_service(conn, seeded) -> str:
    """The configuration side of adding a biller: rows, not code."""
    biller_id = conn.execute(
        "INSERT INTO billers (code, name, protocol) "
        "VALUES ('NETCO', 'NetCo', 'FILE_CSV') RETURNING id"
    ).fetchone()[0]
    service_id = conn.execute(
        "INSERT INTO biller_services (biller_id, name, min_amount, max_amount) "
        "VALUES (%s, 'Internet', 5.00, 10000.00) RETURNING id",
        (biller_id,),
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO fee_rules (service_id, kind, params) VALUES (%s, 'FIXED', %s)",
        (service_id, Jsonb({"fee": "2.50"})),
    )
    return service_id


def request_for(reference: str = "PL7F3A9C2E4B18") -> PaymentRequest:
    return PaymentRequest(reference=reference, account="NC-100010", amount=AMOUNT)


def write_results(directory: Path, rows: list[dict], day: str = "2026-12-14") -> Path:
    path = directory / f"results-{day}.csv"
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=["reference", "status", "biller_reference", "error_code"]
        )
        writer.writeheader()
        writer.writerows(rows)
    return path


def new_payment(seeded, service_id: str, **overrides) -> NewPayment:
    fields = {
        "customer_id": seeded.customer_id,
        "service_id": service_id,
        "amount": AMOUNT,
        "account": "NC-100010",
        "idempotency_key": "key-netco-1",
        "request_hash": "hash-netco-1",
        "agent_id": seeded.agent_id,
    }
    fields.update(overrides)
    return NewPayment(**fields)


# --- the integration on its own ---------------------------------------------


def test_netco_has_no_live_inquiry(batch_dir):
    from src.billers.netco import NetCoBiller

    bill = NetCoBiller().inquiry(BillRequest(account="NC-100010"))

    assert bill.amount is None
    assert "batch" in (bill.note or "").lower()


def test_netco_pay_writes_the_payment_to_the_days_batch_file(batch_dir):
    from src.billers.netco import NetCoBiller

    result = NetCoBiller().pay(request_for())

    assert result.outcome is BillerOutcome.PENDING
    # No reference yet: NetCo's own arrives with the result file.
    assert result.biller_reference is None
    batches = sorted(batch_dir.glob("payments-*.csv"))
    assert len(batches) == 1
    with batches[0].open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert [row["reference"] for row in rows] == ["PL7F3A9C2E4B18"]
    assert rows[0]["amount"] == "250.00"
    assert rows[0]["account"] == "NC-100010"


def test_netco_never_writes_the_same_payment_twice(batch_dir):
    from src.billers.netco import NetCoBiller

    biller = NetCoBiller()
    biller.pay(request_for())
    biller.pay(request_for())  # a retried call must not queue a second row

    batches = sorted(batch_dir.glob("payments-*.csv"))
    with batches[0].open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 1


def test_netco_is_pending_until_the_result_file_arrives(batch_dir):
    from src.billers.netco import NetCoBiller

    biller = NetCoBiller()
    biller.pay(request_for())

    assert biller.check_status("PL7F3A9C2E4B18").outcome is BillerOutcome.PENDING

    write_results(
        batch_dir,
        [
            {
                "reference": "PL7F3A9C2E4B18",
                "status": "SUCCESS",
                "biller_reference": "NC-0000000001",
                "error_code": "",
            }
        ],
    )
    accepted = biller.check_status("PL7F3A9C2E4B18")
    assert accepted.outcome is BillerOutcome.ACCEPTED
    assert accepted.biller_reference == "NC-0000000001"


def test_netco_reports_a_refusal_from_the_result_file(batch_dir):
    from src.billers.netco import NetCoBiller

    write_results(
        batch_dir,
        [
            {
                "reference": "PL7F3A9C2E4B18",
                "status": "FAILED",
                "biller_reference": "NC-0000000002",
                "error_code": "NETCO_ACCOUNT_CLOSED",
            }
        ],
    )

    refused = NetCoBiller().check_status("PL7F3A9C2E4B18")

    assert refused.outcome is BillerOutcome.REJECTED
    assert refused.error_code == "NETCO_ACCOUNT_CLOSED"


# --- and the core drives it without knowing any of that ---------------------


def test_a_netco_payment_completes_through_the_core(conn, seeded, netco_service, batch_dir, ledger):
    from src.billers.netco import NetCoBiller

    fund_wallet(conn, seeded.customer_wallet, NETCO_TOTAL)
    biller = NetCoBiller()

    payment = payments.pay_bill(conn, new_payment(seeded, netco_service), biller)

    # The batch has no immediate answer: the payment waits, the money stays held.
    assert payment.state is PaymentState.SENT_TO_BILLER
    assert ledger(seeded.customer_wallet, "HELD") == NETCO_TOTAL
    assert payment_row(conn, payment.id)["next_check_at"] is not None

    write_results(
        batch_dir,
        [
            {
                "reference": payment.reference,
                "status": "SUCCESS",
                "biller_reference": "NC-0000000003",
                "error_code": "",
            }
        ],
    )
    set_next_check(conn, payment.id, minutes=-1, attempts=0)
    summary = polling.poll_due(conn, {"NETCO": biller})

    assert summary.completed == 1
    assert payment_state(conn, payment.id) == PaymentState.COMPLETED.value
    assert ledger(seeded.customer_wallet, "HELD") == Decimal("0.00")
    assert ledger(seeded.platform_wallet, "AVAILABLE") == FEE
    assert payment_row(conn, payment.id)["biller_reference"] == "NC-0000000003"


def test_the_new_biller_is_reachable_by_its_code(batch_dir):
    from src.billers.netco import NetCoBiller

    assert isinstance(build_biller("netco"), NetCoBiller)
    assert "NETCO" in build_all()


# --- and nothing else had to change ----------------------------------------


def test_only_the_integration_and_one_registry_line_mention_the_new_biller():
    """Brief case 8: a new integration plus configuration, nothing else."""
    mentions = {
        path.relative_to(REPO).as_posix()
        for path in (REPO / "src").rglob("*.py")
        if "NETCO" in path.read_text() or "NetCo" in path.read_text()
    }

    assert mentions == {"src/billers/netco.py", "src/billers/registry.py"}


def test_the_money_core_does_not_import_a_single_adapter():
    imports = _imports_by_module(REPO / "src" / "core")
    adapters = {
        f"src.billers.{name}" for name in ("aquaco", "electroco", "netco", "topupnet", "registry")
    }

    assert _offenders(imports, adapters) == {}


def test_a_biller_adapter_never_imports_the_money_core():
    core = {f"src.core.{path.stem}" for path in (REPO / "src" / "core").glob("*.py")}

    assert _offenders(_imports_by_module(REPO / "src" / "billers"), core) == {}


def _imports_by_module(directory: Path) -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for path in sorted(directory.glob("*.py")):
        modules: set[str] = set()
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ImportFrom) and node.module:
                modules.add(node.module)
            elif isinstance(node, ast.Import):
                modules.update(alias.name for alias in node.names)
        found[path.name] = modules
    return found


def _offenders(imports: dict[str, set[str]], banned: set[str]) -> dict[str, list[str]]:
    return {name: sorted(modules & banned) for name, modules in imports.items() if modules & banned}
