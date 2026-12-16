"""NFR-3: an ElectroCo outage does not block the other three billers."""

from __future__ import annotations

import csv
import hashlib
import hmac
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from decimal import Decimal
from threading import Event
from time import monotonic

from conftest import create_wallet, fund_wallet, ledger_balance
from fastapi.testclient import TestClient

from scripts.seed import SEEDS_DIR
from src.app import app
from src.billers.electroco import ElectroCoBiller
from src.billers.netco import RESULT_FIELDS

DEADLINE = 3.0
FUND = Decimal("100.00")
AMOUNT = "10.00"
TEST_SECRET = "outage-test-only"


def test_electroco_outage_does_not_block_aquaco_topupnet_or_netco(
    conn,
    db_url,
    seeded,
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("PAYLINK_ELECTROCO_API_VERSION", "v1")
    monkeypatch.setenv("PAYLINK_ELECTROCO_MODE", "slow")
    monkeypatch.setenv("PAYLINK_ELECTROCO_SLOW_SECONDS", "12")
    monkeypatch.setenv("PAYLINK_AQUACO_MODE", "normal")
    monkeypatch.setenv("PAYLINK_TOPUPNET_MODE", "normal")
    # Prove the manual signed callback below, not the background dispatcher.
    monkeypatch.setenv("PAYLINK_CALLBACK_DELIVERY", "off")
    monkeypatch.setenv("PAYLINK_TOPUPNET_CALLBACK_SECRET", TEST_SECRET)
    monkeypatch.setenv("PAYLINK_NETCO_BATCH_DIR", str(tmp_path))
    monkeypatch.delenv("PAYLINK_BROKER_URL", raising=False)

    # Observe when the real slow mock is entered. The original wait still runs,
    # including its deadline and BillerTimeout. No API response is stubbed.
    waiting = Event()
    real_wait = ElectroCoBiller._wait

    def observe_wait(biller, deadline):
        waiting.set()
        real_wait(biller, deadline)

    monkeypatch.setattr(ElectroCoBiller, "_wait", observe_wait)
    # The shared fixture seeds only ElectroCo and TopUpNet. Use the same
    # catalogue seed as Compose to add AquaCo and NetCo with their real fees.
    conn.execute(
        (SEEDS_DIR / "0001_billers_services_and_fees.sql").read_text(encoding="utf-8")
    )
    services = dict(
        conn.execute(
            "SELECT b.code, s.id FROM biller_services s JOIN billers b ON b.id=s.biller_id"
        ).fetchall()
    )
    users = {"ELECTROCO": (seeded.customer_id, seeded.customer_wallet)}
    for index, code in enumerate(("AQUACO", "TOPUPNET", "NETCO")):
        customer = conn.execute(
            "INSERT INTO customers (phone, password_hash) VALUES (%s,%s) RETURNING id",
            (f"+20101100000{index}", "test-only"),
        ).fetchone()[0]
        users[code] = customer, create_wallet(conn, "CUSTOMER", customer)
    for _, wallet in users.values():
        fund_wallet(conn, wallet, FUND)

    def pay(code: str) -> tuple[dict, float]:
        body = {
            "customer_id": str(users[code][0]),
            "service_id": str(services[code]),
            "account": "01001234567",
            "amount": AMOUNT,
        }
        if code == "ELECTROCO":
            body["deadline_seconds"] = DEADLINE
        started = monotonic()
        with TestClient(app) as client:
            response = client.post(
                "/payments/pay", json=body, headers={"Idempotency-Key": code}
            )
        elapsed = monotonic() - started
        assert response.status_code == 200, response.text
        return response.json(), elapsed

    with ThreadPoolExecutor(max_workers=4) as workers:
        outage = workers.submit(pay, "ELECTROCO")
        assert waiting.wait(timeout=5), "ElectroCo never reached its slow mock"
        healthy = {
            code: workers.submit(pay, code) for code in ("AQUACO", "TOPUPNET", "NETCO")
        }
        results = {code: future.result(timeout=5) for code, future in healthy.items()}
        assert not outage.done(), (
            "a healthy biller did not return while ElectroCo was waiting"
        )
        a, topup, net = (results[code][0] for code in healthy)
        assert a["state"] == "COMPLETED"
        assert a["biller_reference"].startswith("AQ-")
        assert topup["state"] == net["state"] == "SENT_TO_BILLER"

        # Asynchronous billers succeed when their normal protocol supplies a
        # result. Emulate TopUpNet sending a signed callback and NetCo sending
        # its result file; exercise the real callback and re-query routes.
        with TestClient(app) as client:
            body = json.dumps(
                {
                    "event_id": "outage-test-topupnet",
                    "event_type": "payment.result",
                    "reference": topup["reference"],
                    "biller_reference": "TU-outage-test",
                    "status": "SUCCESS",
                    "amount": AMOUNT,
                    "currency": "EGP",
                    "occurred_at": datetime.now(timezone.utc).isoformat(),
                }
            ).encode()
            signature = hmac.new(TEST_SECRET.encode(), body, hashlib.sha256).hexdigest()
            callback = client.post(
                "/billers/topupnet/callback",
                content=body,
                headers={
                    "X-TopUpNet-Signature": f"sha256={signature}",
                    "Content-Type": "application/json",
                },
            )
            assert callback.status_code == 200, callback.text
            assert callback.json() == {"status": "processed"}
            topup_done = client.get(f"/payments/{topup['reference']}")
            assert topup_done.status_code == 200
            assert topup_done.json()["state"] == "COMPLETED"

            (outbound,) = tmp_path.glob("payments-*.csv")
            with outbound.open(newline="", encoding="utf-8") as handle:
                assert [r["reference"] for r in csv.DictReader(handle)] == [
                    net["reference"]
                ]
            with (tmp_path / f"results-{date.today()}.csv").open(
                "w", newline="", encoding="utf-8"
            ) as handle:
                writer = csv.writer(handle)
                writer.writerow(RESULT_FIELDS)
                writer.writerow([net["reference"], "SUCCESS", "NC-outage-test", ""])
            net_done = client.post(f"/reconciliation/payments/{net['reference']}")
            assert net_done.status_code == 200, net_done.text
            assert net_done.json()["state"] == "COMPLETED"
            assert not outage.done(), (
                "a healthy payment did not settle before ElectroCo timed out"
            )
        failed, elapsed = outage.result(timeout=5)

    assert failed["state"] == "UNKNOWN"
    assert failed["error_code"] == "BILLER_TIMEOUT"
    assert failed["next_check_at"] is not None
    assert DEADLINE <= elapsed < DEADLINE + 2
    held = Decimal(failed["total"])
    assert ledger_balance(conn, users["ELECTROCO"][1], "HELD") == held
    assert ledger_balance(conn, users["ELECTROCO"][1], "AVAILABLE") == FUND - held
    for code, (payment, healthy_elapsed) in results.items():
        wallet = users[code][1]
        assert ledger_balance(conn, wallet, "HELD") == 0
        assert ledger_balance(conn, wallet, "AVAILABLE") == FUND - Decimal(
            payment["total"]
        )
        print(f"{code}: completed; submit={healthy_elapsed:.3f} s")
    states = dict(
        conn.execute("SELECT idempotency_key, state FROM payments").fetchall()
    )
    assert states == {
        "ELECTROCO": "UNKNOWN",
        "AQUACO": "COMPLETED",
        "TOPUPNET": "COMPLETED",
        "NETCO": "COMPLETED",
    }
    print(f"ELECTROCO: UNKNOWN; submit={elapsed:.3f} s; held={held} EGP")
