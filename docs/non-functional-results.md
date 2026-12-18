# PayLink non-functional requirements: measured results

The first six rows are the expected requirements in section 3.3 of the student brief. NFR-7 is an extra requirement in [PayLink's requirements](requirements.md#5-non-functional-requirements-measurable). The suite and focused outage recheck include main through `ed7513ac9b42e28e49c65b5b66c691ee2107635e`. The historical load and same-wallet measurements used the earlier application at `57d056af5406d8322c44721a6d6402ab83140160`; the current NFR-2 run was made on main after the harness fix (#41, `f828666`) and mock-biller state fix (#42, `615b88e`) were merged.

| Requirement | Target | Measured result |
|---|---|---|
| NFR-1 Correctness | 0 double charges and 0 negative balances in duplicate and concurrency tests | **0 double charges and 0 negative end balances** in the covered cases. The duplicate test observed 2 submissions, 1 payment row and 1 mock biller call. The balance race observed 2 submissions, 1 completion and 1 rejection, with both wallet buckets at EGP 0.00. See [hard-case tests](../tests/test_money_core.py) and [HTTP idempotency tests](../tests/test_idempotency_concurrency.py). |
| NFR-2 Performance | 100 completed payments/s for 60 seconds against mock billers | **99.967 completed/s** in the current run: **6,000 of 6,000 payments** completed in the 60-second window at 100 payments/s offered. The steady-state mean over t = 2 to 58 s was **99.982/s**, with a worst second of **99/s**. **Target met.** |
| NFR-3 Resilience | One biller outage does not stop payments to other billers | **3/3 healthy billers completed** while ElectroCo was waiting, on separate customer wallets. **1/1 outage payment** returned `UNKNOWN` with its hold intact. **Partial:** in a separate same-wallet check, a healthy AquaCo payment waited about 3 seconds for the ElectroCo request to time out. |
| NFR-4 Modifiability | Adding a biller touches only Biller Integration and configuration | **0 files changed in the money core or API** in the initial NetCo commit (`e2b144183a6ea0d053d38e3a7708306fa301e44f`): 1 adapter, 1 registry file, 1 environment template and 2 test files. The [containment test](../tests/test_hard_case_8_new_biller.py) found 2 production Python files mentioning NetCo, both under `src/billers/`. |
| NFR-5 Auditability | 100% of money movements have a corresponding audit entry with who, when and why | **9,256/9,256 (100%)** of the benchmark database's ledger entries had a matching audit entry, including top-ups, holds, charges and fees. A follow-up query on the same database found **0** entries without a match with actor type, timestamp and reason. This sample does not measure every other movement, such as refunds and cash top-ups. |
| NFR-6 Testability | At least 70% line coverage on domain logic, measured in CI | **95.98% locally for `src/core`** (1,146/1,194 lines); **87.29%** over `src` and `scripts` using the same flags as CI. Local run: 589 collected, 586 passed, 3 skipped (RabbitMQ tests; the CI test job supplies RabbitMQ and rejects skips). |
| NFR-7 Timeliness | 10 s biller deadline and the customer is told the payment is processing | **10.02 s** for the [12-second ElectroCo hard-case test](../tests/test_hard_case_2_deadline.py), which finished `UNKNOWN` with funds held. The test in the same file with a short deadline asserts the fake SMS contains "being processed". |

## Run the load benchmark

Prerequisites: install `requirements.txt` on a POSIX host (Linux, macOS, or WSL) and create an **empty disposable PostgreSQL database**, accessible on loopback and named `paylink_load` or starting with `paylink_load`. From the repo root, run this one command, substituting your local PostgreSQL credentials:

```sh
PAYLINK_LOAD_DATABASE_URL=postgresql://paylink:paylink@127.0.0.1:5432/paylink_load python -m benchmarks.load_payments
```

The command refuses a database with existing user objects, applies the five migrations and four seeds, runs a private single-worker Uvicorn server, and creates and funds 120 synthetic customer wallets. It writes `/tmp/paylink-load-results.json` by default; use `--output` to change the path. Use a fresh database for each run. The benchmark does not run under pytest or CI and does not count toward their coverage. Exit code `1` with a written report means the sustained target or integrity check failed; the results file still records what happened.

The generator schedules one arrival per 10 ms slot for 60 seconds, with up to 512 HTTP requests in flight. It records past-due and full slots instead of queueing a catch-up burst. All requests have distinct keys and use `POST /payments/pay` with a bill amount of EGP 10.00 and no agent. Work is split between the two synchronous mocks in normal mode, ElectroCo v1 and AquaCo. TopUpNet and NetCo normally accept work and settle later, so the load run does not count them as completed payments. Setup and post-run verification are outside the measured window. No retries are used; completions after the window are reported separately.

### Current run

The current run, on main with harness fix #41 (`f828666`) and mock-biller state fix #42 (`615b88e`) merged, used Anas's Mac with native PostgreSQL, one Uvicorn worker, the two synchronous mock billers over loopback, EGP 10.00 bills, no agent, 390 of 512 requests in flight, and a 400-connection cap. The harness sent HTTP `POST /payments/pay` requests, alternating ElectroCo and AquaCo. It completed 6,000 of 6,000 payments in the 60-second window at 100 payments per second offered: 99.967 completed/s, a 99.982/s steady-state mean over t = 2 to 58 s, and a worst second of 99/s.

The run's raw JSON is not committed; its captured terminal output is in [load-run-99.967.png](load-run-99.967.png), which shows the 60-second window, 6,000 of 6,000 payments completed at 100 payments/s offered on one worker, with in-flight requests capped by PostgreSQL's `max_connections` of 400.

### Historical run: 16 December 2026

That historical run used a revision without the fraud module, and its throughput was capped by the mock biller copying its whole store four times per payment; the later harness and mock-biller fixes address both.

That run recorded **35.933 completed/s**, with 2,156 completions in the 60-second window, 128 after it, and 0 of the 60 one-second buckets reaching 100.

Application revision measured: `57d056af5406d8322c44721a6d6402ab83140160`. This result predates the changes to push notifications and shared mock-biller state.

Machine: Linux VM with **one usable logical CPU** on an Intel Xeon Platinum 8375C @ 2.90 GHz and **about 2 GB RAM**. Ubuntu 22.04 userland, Python 3.10.12, PostgreSQL 16.2 (`fsync=on`, `synchronous_commit=on`). Load generator, one Uvicorn worker and PostgreSQL shared this VM. HTTP used loopback. Notifications used the default in-process mode, not RabbitMQ; this does not measure the Compose deployment or a production capacity ceiling.

- **6,000** target slots; **2,284** requests started and eventually completed (1,120 ElectroCo and 1,164 AquaCo). **0.00%** errors among started requests. **3,716** slots were not started (1,462 at the in-flight limit, 2,254 missed by the generator). Including late completions and unstarted slots, **64.067%** of target payments did not complete in the 60-second window.
- Request latency: **p50 3,312 ms, p95 4,129 ms, p99 4,691 ms**. The timer runs from the client's request call to a parsed response, excluding the generator's measured delay before making that call.
- **121** wallets checked (120 customers and the platform). The checks found **0** payment/response mismatches, **0** payment-ledger mismatches, **0** wallet balance mismatches (SQL and HTTP), and **0** negative ending wallet buckets. All **9,256** rows had a matching audit entry.
- The shared CPU was saturated during steady load: `/proc/stat` idle and I/O-wait counters did not increase between 18:48:38 and 18:49:35 UTC. PostgreSQL activity snapshots also showed up to **10** sessions waiting on locks, and PostgreSQL logged waits on customer advisory locks. CPU and lock waits limited the combined client/API/database run; this measurement does not isolate how much each process contributed. The app opens a PostgreSQL connection per request. No changes to locking, connection handling or application behaviour were made for the run.

The raw output of that earlier run is [load-payment-results.json](load-payment-results.json): it holds the 35.933/s run above, not the 99.967/s run, and it includes the 60 per-second completion counts and the reconciliation checks. An initial run with a generator that could catch up after a late slot yielded 37.683/s. The recorded run corrects that pacing issue, not the application, and does not meet the target either.

## Run the biller outage test

Point `PAYLINK_TEST_DATABASE_URL` at a **disposable, migrated** PostgreSQL test database (pytest truncates data), then run:

```sh
python -m pytest -qs tests/test_biller_outage_isolation.py
```

The test starts a payment with ElectroCo in its real `slow` mode (12 seconds, a 3-second caller deadline). It starts the other three while ElectroCo is waiting. AquaCo completes immediately. To finish the normal asynchronous flows, the test supplies a signed result through TopUpNet's callback endpoint and a successful result file to NetCo's re-query route. The test disables the automatic dispatcher and checks that the signed callback itself is accepted as `processed`. Both asynchronous payments settle before ElectroCo returns. ElectroCo returned in **3.036 s** in the focused recheck with `BILLER_TIMEOUT`, a scheduled re-query and **EGP 12.50** still held. All three healthy wallets had no funds held after completion.

This proves isolation across different customers, not within a single wallet or during saturation by many failed requests. In the separate same-wallet probe on `57d056af5406d8322c44721a6d6402ab83140160`, an AquaCo response took **3.019 s** while ElectroCo took **3.034 s**, consistent with the customer transaction lock being held through the slow call. This measurement did not change the transaction boundary or test automatic callback delivery by the TopUpNet fake.
