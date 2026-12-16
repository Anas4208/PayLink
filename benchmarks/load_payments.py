"""Manual NFR-2 benchmark. See docs/non-functional-results.md before running."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import platform
import socket
import subprocess
import sys
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from tempfile import TemporaryFile
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import psycopg

RATE = 100
SECONDS = 60
# The velocity rule blocks an account after five payments in 60 s
# (src/core/fraud.py: VELOCITY_MAX_PAYMENTS = 5), so a run tops out at
# WALLETS x 5 completions however fast the app is. 6,000 arrivals at five per
# account needs 1,200 accounts; 1,500 gives 6,000 / 1,500 = 4 payments per
# account, one every 15 s, so no account is ever near the rule.
WALLETS = 1500
# 100 arrivals/s at up to 5 s of latency needs 500 requests in flight. The app
# opens one PostgreSQL connection per request (src/core/db.py:get_connection),
# so the real ceiling is the server's max_connections; in_flight_budget() clamps
# this to what the running server allows.
MAX_IN_FLIGHT = 512
# Connections the run keeps clear of the server's max_connections: the
# benchmark's own connections, the migration and seed runs, and PostgreSQL's
# superuser reserve.
CONNECTION_HEADROOM = 10
# The gate is the steady middle of the window: the first seconds are the ramp
# and the last are the drain, so they cannot be required to carry the full rate.
STEADY_FROM_SECOND = 2
STEADY_TO_SECOND = 58
# Two things stop a perfect run from landing on exactly RATE every second, and
# neither is a capacity miss: a few requests are still in flight when the window
# closes (they are reported in completed_after_window, not in a bucket), and a
# completion landing either side of a second boundary moves a count between two
# buckets. A proof run offering 20/s printed
# 20, 20, 20, 19, 20, 21, 20, 19, 21, 19 with 199 of 200 inside the window. So
# the sustained mean may fall this far short of the target, and no single steady
# second may fall this far short of it.
TARGET_TOLERANCE_PERCENT = 1
STEADY_FLOOR_PERCENT = 95
HTTP_TIMEOUT = 15
BILLERS = ("ELECTROCO", "AQUACO")
AMOUNT = Decimal("10.00")
FEE = Decimal("2.50")
FUND = Decimal("1000.00")


@dataclass(frozen=True)
class Response:
    sequence: int
    outcome: str
    elapsed_ms: float
    scheduling_ms: float
    finished_at: float
    reference: str | None = None


def prepare_database(url: str) -> dict:
    target = urlsplit(url)
    if (
        target.scheme not in ("postgresql", "postgres")
        or target.hostname not in ("127.0.0.1", "localhost", "::1")
        or not target.path.startswith("/paylink_load")
        or target.query
    ):
        raise ValueError(
            "Use a disposable, empty local database named paylink_load* (no DSN options)"
        )
    with psycopg.connect(url, connect_timeout=5) as conn:
        if conn.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') "
            "AND n.nspname NOT LIKE 'pg_toast%')"
        ).fetchone()[0]:
            raise ValueError(
                "The load database is not empty; create a new one for this run"
            )
        postgres = conn.execute("SHOW server_version").fetchone()[0]
        fsync = conn.execute("SHOW fsync").fetchone()[0]
        synchronous_commit = conn.execute("SHOW synchronous_commit").fetchone()[0]
        max_connections = int(conn.execute("SHOW max_connections").fetchone()[0])
    return {
        "postgres": postgres,
        "fsync": fsync,
        "synchronous_commit": synchronous_commit,
        "max_connections": max_connections,
    }


def in_flight_budget(max_connections: int) -> int:
    """Requests the generator may keep in flight without exhausting connections.

    The API opens one PostgreSQL connection per request, so a request in flight
    is a connection. Raising max_connections needs a server restart, which this
    benchmark does not own, so the budget is clamped under the limit the running
    server actually has rather than guessed at.
    """
    return max(1, min(MAX_IN_FLIGHT, max_connections - CONNECTION_HEADROOM))


@contextmanager
def api(url: str):
    # A private listener selected by the OS; passing the open socket has no port race.
    env = {
        **os.environ,
        "DATABASE_URL": url,
        "PAYLINK_ELECTROCO_API_VERSION": "v1",
        "PAYLINK_ELECTROCO_MODE": "normal",
        "PAYLINK_AQUACO_MODE": "normal",
    }
    # The standalone benchmark must not use an existing deployment's broker
    # or biller state, or start a dispatcher targeting a different local API.
    env.pop("PAYLINK_BROKER_URL", None)
    env.pop("PAYLINK_BILLER_STATE_DIR", None)
    env["PAYLINK_CALLBACK_DELIVERY"] = "off"
    for module, args in (("scripts.migrate", ["up"]), ("scripts.seed", [])):
        subprocess.run([sys.executable, "-m", module, *args], env=env, check=True)
    with socket.socket() as listener, TemporaryFile(mode="w+b") as log:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        server = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "src.app:app",
                "--fd",
                str(listener.fileno()),
                "--no-access-log",
            ],
            pass_fds=(listener.fileno(),),
            stdout=log,
            stderr=subprocess.STDOUT,
            env=env,
        )
        try:
            yield f"http://127.0.0.1:{port}"
        finally:
            server.terminate()
            try:
                server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()
            log.seek(0)
            for line in log:
                if b"ERROR" in line or b"Traceback" in line:
                    sys.stderr.write(line.decode(errors="replace"))


async def setup(client: httpx.AsyncClient) -> tuple[list[dict], dict]:
    for _ in range(60):
        try:
            response = await client.get("/health", timeout=0.5)
            if response.status_code == 200:
                break
        except httpx.RequestError:
            pass
        await asyncio.sleep(0.1)
    else:
        raise RuntimeError("Local PayLink API did not become ready")
    services = (await client.get("/billers")).raise_for_status().json()
    service_ids = {
        b["code"]: b["services"][0]["id"] for b in services if b["code"] in BILLERS
    }
    customers = []
    for index in range(WALLETS):
        customer = (
            (
                await client.post(
                    "/customers",
                    json={
                        "phone": f"+20108000{index:04d}",
                        "password": "benchmark-only",
                    },
                )
            )
            .raise_for_status()
            .json()
        )
        (
            await client.post(
                f"/wallets/{customer['wallet_id']}/topups",
                json={"amount": str(FUND), "method": "CARD"},
            )
        ).raise_for_status()
        customers.append(customer)
    return customers, service_ids


async def run_load(
    client: httpx.AsyncClient,
    customers: list[dict],
    services: dict,
    prefix: str,
    in_flight_budget: int,
):
    loop = asyncio.get_running_loop()
    start = loop.time()
    in_flight = set()
    outcomes = []
    missed = Counter()

    async def send(sequence: int, due: float):
        sent = loop.time()
        biller = BILLERS[(sequence + sequence // WALLETS) % len(BILLERS)]
        reference = None
        try:
            response = await client.post(
                "/payments/pay",
                headers={"Idempotency-Key": f"{prefix}-{sequence}"},
                json={
                    "customer_id": customers[sequence % WALLETS]["id"],
                    "service_id": services[biller],
                    "account": "01001234567",
                    "amount": str(AMOUNT),
                },
            )
            if response.status_code == 200:
                body = response.json()
                verdict = body["state"]
                reference = body["reference"]
            else:
                verdict = f"HTTP_{response.status_code}"
        except (httpx.RequestError, ValueError, KeyError) as error:
            verdict = type(error).__name__
        finished = loop.time()
        outcomes.append(
            Response(
                sequence,
                verdict,
                1000 * (finished - sent),
                1000 * (sent - due),
                finished - start,
                reference,
            )
        )

    # Open loop: arrivals are scheduled from the clock, not from response completions.
    # No retries or unbounded queue; every missed arrival counts against the target.
    for sequence in range(RATE * SECONDS):
        due = start + sequence / RATE
        await asyncio.sleep(max(0, due - loop.time()))
        # A late generator must not replay missed slots in a catch-up burst.
        # That would silently change the offered rate and overfill the queue.
        if loop.time() >= due + 1 / RATE:
            missed["scheduler_missed_slot"] += 1
        elif len(in_flight) >= in_flight_budget:
            missed["in_flight_limit"] += 1
        else:
            task = asyncio.create_task(send(sequence, due))
            in_flight.add(task)
            task.add_done_callback(in_flight.discard)
    await asyncio.sleep(max(0, start + SECONDS - loop.time()))
    await asyncio.gather(*in_flight)
    return outcomes, missed, loop.time() - start


def percentiles(values: list[float]) -> dict:
    ordered = sorted(values)
    return {
        f"p{p}": round(ordered[math.ceil(len(ordered) * p / 100) - 1], 3)
        if ordered
        else None
        for p in (50, 95, 99)
    }


def verify_database(
    url: str, customers: list[dict], outcomes: list[Response], prefix: str
) -> dict:
    expected_wallets = {c["id"]: c["wallet_id"] for c in customers}
    completed_responses = {
        r.sequence: r.reference for r in outcomes if r.outcome == "COMPLETED"
    }
    expected_available = dict.fromkeys(expected_wallets.values(), FUND)
    counts = Counter(
        dict.fromkeys(
            (
                "unexpected_payments",
                "non_completed_payment_rows",
                "payment_detail_mismatches",
                "payment_ledger_mismatches",
                "wallet_ledger_mismatches",
            ),
            0,
        )
    )
    committed = {}
    with psycopg.connect(url, connect_timeout=5) as conn:
        platform_wallet = str(
            conn.execute(
                "SELECT id FROM wallets WHERE owner_type='PLATFORM'"
            ).fetchone()[0]
        )
        expected_available[platform_wallet] = Decimal("0.00")
        rows = conn.execute(
            "SELECT p.id, p.idempotency_key, p.reference, p.customer_id, p.amount, p.fee, "
            "p.total, p.state, b.code FROM payments p JOIN biller_services s ON s.id=p.service_id "
            "JOIN billers b ON b.id=s.biller_id"
        ).fetchall()
        entries = defaultdict(Counter)
        ledger_totals = Counter()
        for payment, wallet, kind, bucket, value in conn.execute(
            "SELECT payment_id, wallet_id, entry_type, bucket, amount FROM ledger_entries"
        ):
            entries[payment][str(wallet), kind, bucket, value] += 1
            ledger_totals[str(wallet), bucket] += value
        for (
            payment,
            key,
            reference,
            customer,
            amount,
            fee,
            total,
            state,
            biller,
        ) in rows:
            wallet = expected_wallets.get(str(customer))
            if not key.startswith(f"{prefix}-") or wallet is None:
                counts["unexpected_payments"] += 1
                continue
            if state != "COMPLETED":
                counts["non_completed_payment_rows"] += 1
                continue
            sequence = int(key.rsplit("-", 1)[-1])
            committed[sequence] = reference
            if (
                (amount, fee, total) != (AMOUNT, FEE, AMOUNT + FEE)
                or biller != BILLERS[(sequence + sequence // WALLETS) % len(BILLERS)]
                or wallet != customers[sequence % WALLETS]["wallet_id"]
            ):
                counts["payment_detail_mismatches"] += 1
            expected_available[wallet] -= AMOUNT + FEE
            expected_available[platform_wallet] += FEE
            expected_entries = Counter(
                (
                    (wallet, "HOLD", "AVAILABLE", -(AMOUNT + FEE)),
                    (wallet, "HOLD", "HELD", AMOUNT + FEE),
                    (wallet, "CHARGE", "HELD", -(AMOUNT + FEE)),
                    (platform_wallet, "FEE_INCOME", "AVAILABLE", FEE),
                )
            )
            if entries[payment] != expected_entries:
                counts["payment_ledger_mismatches"] += 1
        for wallet, expected in expected_available.items():
            if (
                ledger_totals[wallet, "AVAILABLE"] != expected
                or ledger_totals[wallet, "HELD"] != 0
            ):
                counts["wallet_ledger_mismatches"] += 1
        ledger_rows, audited = conn.execute(
            "SELECT count(*), count(*) FILTER (WHERE EXISTS (SELECT 1 FROM audit_log a "
            "WHERE a.entity_type='LEDGER_ENTRY' AND a.entity_id=l.id::text "
            "AND a.action='LEDGER_' || l.entry_type)) FROM ledger_entries l"
        ).fetchone()
    counts["response_commit_mismatches"] = len(
        committed.items() ^ completed_responses.items()
    )
    counts["negative_wallet_bucket_balances"] = sum(
        value < 0 for value in ledger_totals.values()
    )
    counts["unaudited_ledger_entries"] = ledger_rows - audited
    return {
        "consistent": not any(counts.values()),
        "committed_completed": len(committed),
        "ledger_rows": ledger_rows,
        "audited_ledger_rows": audited,
        "wallets_checked": len(expected_available),
        "mismatches": dict(counts),
        "expected_available": expected_available,
    }


async def benchmark(base: str, url: str, in_flight: int) -> dict:
    async with httpx.AsyncClient(
        base_url=base,
        timeout=HTTP_TIMEOUT,
        trust_env=False,
        limits=httpx.Limits(
            max_connections=in_flight, max_keepalive_connections=in_flight
        ),
    ) as client:
        customers, services = await setup(client)
        prefix = f"load-{uuid4().hex}"
        print("Starting 60-second measurement window", flush=True)
        outcomes, missed, elapsed = await run_load(
            client, customers, services, prefix, in_flight
        )
        print(
            "Measurement and drain finished; checking the ledger and wallets",
            flush=True,
        )
        database = verify_database(url, customers, outcomes, prefix)
        expected_available = database.pop("expected_available")
        wallet_api_mismatches = 0
        for wallet, available in expected_available.items():
            try:
                response = (await client.get(f"/wallets/{wallet}")).raise_for_status()
                body = response.json()
                amounts = tuple(
                    Decimal(body[bucket]) for bucket in ("available", "held", "total")
                )
                if amounts != (available, Decimal("0.00"), available):
                    wallet_api_mismatches += 1
            except (httpx.HTTPError, ValueError, KeyError, TypeError, InvalidOperation):
                wallet_api_mismatches += 1
        database["mismatches"]["wallet_api_mismatches"] = wallet_api_mismatches
        database["consistent"] = not any(database["mismatches"].values())
    completed = [r for r in outcomes if r.outcome == "COMPLETED"]
    per_second = Counter(
        int(r.finished_at) for r in completed if r.finished_at < SECONDS
    )
    counts = [per_second[i] for i in range(SECONDS)]
    arrivals = RATE * SECONDS
    steady_from = min(STEADY_FROM_SECOND, SECONDS - 1)
    steady_to = min(STEADY_TO_SECOND, SECONDS - 1)
    steady = counts[steady_from : steady_to + 1]
    steady_mean = round(sum(steady) / len(steady), 3) if steady else 0.0
    sustained_floor = RATE * (100 - TARGET_TOLERANCE_PERCENT) // 100
    steady_floor = RATE * STEADY_FLOOR_PERCENT // 100
    outcome_mix = dict(Counter(r.outcome for r in outcomes))
    not_completed = {
        name: count for name, count in outcome_mix.items() if name != "COMPLETED"
    }
    unstarted = sum(missed.values())
    # A number is only a capacity measurement if the whole target load was
    # actually offered and every payment that came back was a completed one.
    # Without these two checks a run whose traffic was mostly refused still
    # prints a plausible rate, which is how 10.000/s looked like a result.
    invalid_reasons = []
    if unstarted:
        invalid_reasons.append(
            f"{unstarted} of {arrivals} arrival slots were never sent ({dict(missed)})"
            ", so the offered load was below the target"
        )
    if not_completed:
        invalid_reasons.append(
            f"the outcome mix is not all COMPLETED ({not_completed}): refused or failed "
            "payments are not throughput"
        )
    if not database["consistent"]:
        invalid_reasons.append(
            f"the ledger and wallet checks did not pass ({database['mismatches']})"
        )
    worst_second = counts.index(min(counts))
    return {
        "target_payments_per_second": RATE,
        "window_seconds": SECONDS,
        "scheduled_arrivals": arrivals,
        "requests_started": len(outcomes),
        "max_in_flight": in_flight,
        "in_flight_requested": MAX_IN_FLIGHT,
        "in_flight_capped_by_max_connections": in_flight < MAX_IN_FLIGHT,
        "client_timeout_seconds": HTTP_TIMEOUT,
        "billers": BILLERS,
        "offered_per_biller": arrivals // len(BILLERS),
        "unstarted": dict(missed),
        "outcomes": outcome_mix,
        "completed_in_window": sum(counts),
        "completed_after_window": len(completed) - sum(counts),
        "completed_per_second_in_window": round(sum(counts) / SECONDS, 3),
        "completions_in_each_second": counts,
        "worst_second": worst_second,
        "worst_second_completions": min(counts),
        "steady_state_gate_seconds": [steady_from, steady_to],
        "steady_state_mean_completions_per_second": steady_mean,
        "steady_state_min_completions_per_second": min(steady) if steady else 0,
        "steady_state_floor_completions_per_second": steady_floor,
        "sustained_floor_completions_per_second": sustained_floor,
        "steady_state_worst_second": (
            steady_from + steady.index(min(steady)) if steady else None
        ),
        "elapsed_including_drain_seconds": round(elapsed, 3),
        "run_valid": not invalid_reasons,
        "invalid_reasons": invalid_reasons,
        "sustained_target_met": bool(steady)
        and not invalid_reasons
        and steady_mean >= sustained_floor
        and min(steady) >= steady_floor,
        "error_rate_percent_of_started": round(
            100 * (len(outcomes) - len(completed)) / len(outcomes), 3
        )
        if outcomes
        else None,
        "not_completed_in_window_percent_of_target": round(
            100 * (arrivals - sum(counts)) / arrivals, 3
        ),
        "all_request_latency_ms": percentiles([r.elapsed_ms for r in outcomes]),
        "completed_request_latency_ms": percentiles([r.elapsed_ms for r in completed]),
        "client_scheduling_delay_ms": percentiles([r.scheduling_ms for r in outcomes]),
        "database_integrity": database,
    }


def print_summary(result: dict, output: Path) -> None:
    """Print what a reader needs to judge the number, or say there is no number."""
    counts = result["completions_in_each_second"]
    mix = ", ".join(
        f"{name} {count}" for name, count in sorted(result["outcomes"].items())
    )
    worst = min(counts)
    print(
        f"started {result['requests_started']} of {result['scheduled_arrivals']} "
        f"slots; outcomes: {mix or 'none'}; "
        f"worst second {worst}/s at t={counts.index(worst)}s; "
        f"in flight {result['max_in_flight']} of {result['in_flight_requested']} "
        f"wanted (PostgreSQL max_connections {result['postgres_max_connections']})",
        flush=True,
    )
    print(
        f"steady state t={result['steady_state_gate_seconds'][0]}"
        f"-{result['steady_state_gate_seconds'][1]}s: mean "
        f"{result['steady_state_mean_completions_per_second']}/s, worst "
        f"{result['steady_state_min_completions_per_second']}/s at "
        f"t={result['steady_state_worst_second']}s; gate "
        f"{result['sustained_floor_completions_per_second']}/s mean and no second "
        f"under {result['steady_state_floor_completions_per_second']}/s",
        flush=True,
    )
    if result["run_valid"]:
        print(
            f"{result['completed_per_second_in_window']:.3f} completed/s in the "
            f"{result['window_seconds']} s window; results: {output}",
            flush=True,
        )
        return
    print("RUN NOT VALID: this run produced no throughput number", flush=True)
    for reason in result["invalid_reasons"]:
        print(f"  - {reason}", flush=True)
    print(f"raw counts only, not a rate: {output}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output", type=Path, default=Path("/tmp/paylink-load-results.json")
    )
    args = parser.parse_args()
    url = os.environ.get("PAYLINK_LOAD_DATABASE_URL", "")
    prepared = prepare_database(url)
    in_flight = in_flight_budget(prepared["max_connections"])
    machine = {
        "recorded_at_utc": datetime.now(timezone.utc).isoformat(),
        "os": platform.platform(),
        "architecture": platform.machine(),
        "logical_cpus_available": len(os.sched_getaffinity(0))
        if hasattr(os, "sched_getaffinity")
        else os.cpu_count(),
        "python": platform.python_version(),
        **prepared,
    }
    with api(url) as base:
        result = {"environment": machine, **asyncio.run(benchmark(base, url, in_flight))}
    result["postgres_max_connections"] = prepared["max_connections"]
    args.output.write_text(
        json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print_summary(result, args.output)
    return 0 if result["sustained_target_met"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
