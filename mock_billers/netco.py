"""NetCo as its own service: a daily batch of CSV, answered by a result file.

What src/billers/netco.py does in process, over the wire the brief describes for
this biller: no live inquiry, no immediate answer, two CSV files.

  GET  /bills/{account}  no bill: the customer types the amount
  POST /batch    add rows to today's batch; the answer is 202 and PENDING
  GET  /results  today's result file, what came back
  POST /settle   run the overnight settlement now instead of waiting
  GET  /health   liveness

The two files live in MOCK_NETCO_DIR (default var/netco, inside the container):

  payments-YYYY-MM-DD.csv  reference,account,amount,currency   what we sent
  results-YYYY-MM-DD.csv   reference,status,biller_reference,error_code

A row that no result file mentions yet is still in the batch, so the biller
answers PENDING rather than guessing, and the core re-queries on its own
schedule. MOCK_NETCO_SETTLE_SECONDS (default 2) is how long this mock pretends
the batch takes: a real NetCo settles the next morning, and a stack that had to
wait until tomorrow to show a completed payment would show nothing.

MOCK_NETCO_MODE=refuse writes FAILED rows instead, which is the batch biller's
own refusal and the path a settlement difference report is built from.
"""

from __future__ import annotations

import asyncio
import csv
import io
import os
from datetime import date
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from mock_billers.common import (
    deterministic_reference,
    mode_from,
    run,
    seconds_from,
)

DEFAULT_PORT = 8104
DIR_ENV = "MOCK_NETCO_DIR"
DEFAULT_DIR = "var/netco"
SETTLE_SECONDS_ENV = "MOCK_NETCO_SETTLE_SECONDS"
MODE_ENV = "MOCK_NETCO_MODE"
MODES = ("normal", "refuse")

OUTBOUND_FIELDS = ("reference", "account", "amount", "currency")
RESULT_FIELDS = ("reference", "status", "biller_reference", "error_code")
REFUSAL_CODE = "NETCO_REFUSED"
CSV_TYPE = "text/csv; charset=utf-8"

app = FastAPI(title="NetCo mock biller", version="1.0.0")


class BatchIn(BaseModel):
    """One row of the batch, as the adapter uploads it."""

    reference: str
    account: str
    amount: str
    currency: str = "EGP"


def batch_dir() -> Path:
    return Path(os.environ.get(DIR_ENV) or DEFAULT_DIR)


def outbound_path() -> Path:
    return batch_dir() / f"payments-{date.today().isoformat()}.csv"


def results_path() -> Path:
    return batch_dir() / f"results-{date.today().isoformat()}.csv"


def read_rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def append_rows(path: Path, rows: list[dict], fields: tuple[str, ...]) -> None:
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    write_header = not path.exists()
    with path.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        if write_header:
            writer.writeheader()
        writer.writerows(rows)


def add_to_batch(payload: BatchIn) -> bool:
    """One row per reference: a retried upload must not queue the payment twice."""
    existing = {row.get("reference") for row in read_rows(outbound_path())}
    if payload.reference in existing:
        return False
    append_rows(
        outbound_path(),
        [
            {
                "reference": payload.reference,
                "account": payload.account,
                "amount": payload.amount,
                "currency": payload.currency,
            }
        ],
        OUTBOUND_FIELDS,
    )
    return True


def settle() -> int:
    """Write a result for every row in the open batch that has none yet."""
    done = {row.get("reference") for row in read_rows(results_path())}
    refused = mode_from(MODE_ENV, MODES) == "refuse"
    rows = []
    for row in read_rows(outbound_path()):
        reference = row.get("reference")
        if not reference or reference in done:
            continue
        rows.append(
            {
                "reference": reference,
                "status": "FAILED" if refused else "SUCCESS",
                "biller_reference": "" if refused else deterministic_reference("NC-", reference),
                "error_code": REFUSAL_CODE if refused else "",
            }
        )
    append_rows(results_path(), rows, RESULT_FIELDS)
    return len(rows)


async def settle_later() -> None:
    await asyncio.sleep(seconds_from(SETTLE_SECONDS_ENV, 2.0))
    settle()


@app.get("/health")
def health() -> dict:
    return {"status": "UP", "service": "netco"}


@app.get("/bills/{account}")
def bill(account: str) -> dict:
    """No live inquiry: a batch biller answers the next morning, so there is no bill."""
    return {
        "account": account,
        "amount": None,
        "currency": "EGP",
        "note": "Batch biller: there is no live inquiry, the customer enters the amount.",
    }


@app.post("/batch")
async def upload(request: Request) -> JSONResponse:
    raw = (await request.body()).decode("utf-8", errors="replace")
    try:
        rows = [row for row in csv.DictReader(io.StringIO(raw)) if (row.get("reference") or "").strip()]
    except csv.Error:
        return JSONResponse(
            status_code=400,
            content={"error": "the batch is not a CSV file this service understands"},
        )
    accepted = 0
    for row in rows:
        payload = BatchIn(
            reference=row["reference"].strip(),
            account=(row.get("account") or "").strip(),
            amount=(row.get("amount") or "0.00").strip(),
            currency=(row.get("currency") or "EGP").strip(),
        )
        accepted += 1 if add_to_batch(payload) else 0
    if accepted:
        # The batch closes on its own schedule, not in this request.
        asyncio.create_task(settle_later())
    return JSONResponse(
        status_code=202,
        content={"accepted": accepted, "batch_file": outbound_path().name},
    )


@app.post("/settle")
def settle_now() -> dict:
    return {"settled": settle(), "results_file": results_path().name}


@app.get("/results")
def results() -> Response:
    path = results_path()
    if not path.exists():
        return Response(content=",".join(RESULT_FIELDS) + "\n", media_type=CSV_TYPE)
    return Response(content=path.read_text(encoding="utf-8"), media_type=CSV_TYPE)


def main() -> None:
    run(app, DEFAULT_PORT)


if __name__ == "__main__":
    main()
