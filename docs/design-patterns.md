# The five design patterns, and where they live

The brief asks for at least five patterns applied for a real reason, and for each
one a short note: the problem, the code before, the AI prompt and answer, the
critique of that answer, and the final code. This file is that set of notes plus
the mapping table.

How to read "the code before": it is the shape the code had, or would have had,
without the pattern. Where that shape is in the history or written into a module
docstring, the note says so and names the file; it is not reconstructed from
memory. Where a pattern was designed in from its first commit, the note says
that too, and the prompt-log entry it came from is named. The prompt log itself
is [`docs/prompt-log.md`](prompt-log.md).

## Mapping: pattern to folder

| Pattern | Folder | The classes that carry it |
|---|---|---|
| Adapter, with a Factory | `src/billers/` | `BillerInterface`, `CallbackSource`, the four adapters and `electroco_v2.py`, `build_biller` / `build_all` / `_adapter_for` in `registry.py` |
| Strategy | `src/core/fees.py` | `FeeStrategy`, `FixedFee`, `PercentageFee`, `TieredFee`, `PromotionFee`, chosen by `_fixed` / `_percentage_min` / `_tiered` |
| State | `src/core/payments.py`, `src/core/types.py` | `PaymentState`, `_require_state`, `_transition` |
| Chain of Responsibility | `src/core/fraud.py` | `FraudRule`, `BlockedAccountRule`, `VelocityRule`, `SinglePaymentLimitRule`, `DailyLimitRule`, `build_chain` |
| Observer, then a broker | `src/notifications/`, `src/broker/` | `Notifier`, `MessagePublisher`, `default_publisher`, `AmqpBroker`, the two workers |

## 1. Adapter, with a Factory

**Problem.** Four billers speak four protocols: REST/JSON, SOAP-style XML over
HTTP, an asynchronous callback, and a daily CSV batch. A fifth version of one of
them changes the field names, the units and the signing. The payment path must
not know any of that: it has a reference, an account, an amount and a deadline,
and it needs one of five outcomes back.

**The code before.** Nothing: billers did not exist in Phase 1. The shape the
pattern prevents is the one every payment path grows without it, a branch on the
biller's code inside the payment function, which is also the shape that makes the
ElectroCo v2 change in [`docs/electroco-v2-change.md`](electroco-v2-change.md)
reach the ledger.

**Prompt and answer.** The class diagram was produced from a prompt recorded on
2026-11-25 (prompt log, "Domain Class & Database ER Diagrams"), which asked for
the pattern interfaces by name: `BillerAdapter` and `BillerAdapterFactory`. The
answer produced the interfaces but put mutable balance columns on `WALLETS` and
used floating point for money, which is the part that had to be corrected.

**Critique.** The interfaces were right and the data model was wrong, in the one
place the brief repeats: money is never a float and a balance is never a column.
The correction is what the schema now does (see
[ADR 0003](adr/0003-data-ownership.md)). The adapter shape survived review
unchanged, and the first biller commit (PR #9) already had `BillerInterface`
behind which the fakes sat.

**The code now.** `BillerInterface.pay` and `.inquiry` are the only two calls the
core makes; `registry.build_biller` is the only place a biller code maps to a
class; `_adapter_for` reads `PAYLINK_ELECTROCO_API_VERSION` and returns the v2
adapter for the same `ELECTROCO` code. The containment test
(`tests/test_hard_case_8_new_biller.py`) fails if a biller's name appears outside
`src/billers/`.

## 2. Strategy

**Problem.** Four fee shapes live in the same table: a fixed fee, a percentage
with a minimum, a tiered fee, and a promotion that makes the fee zero between two
dates. The fee decides the total the customer is held for, so it cannot be
approximated and it must be quotable before the payment exists.

**The code before.** The first version of the engine was a single function with a
branch per kind, reading `params` as a dictionary. The two prompt-log entries of
2026-12-13 record what went wrong with it: it was correct in isolation and called
by nobody, so every payment charged a fee of zero, and its lookup had a branch
for "all services" that could never run because the schema requires a service id
on every rule, with the tie-break between two applicable rules left implicit.

**Prompt and answer.** Two prompts, both logged on 2026-12-13: one to build the
engine, one to make the choice between competing rules visible instead of
arbitrary.

**Critique.** Both answers were "fixed and accepted", and both fixes came from
review rather than from the tests: the tests could not fail for a module nothing
called, and they could not see a tie-break that was never exercised. The lesson
recorded in the log is the one that matters here: a green module is not a used
module.

**The code now.** One `FeeStrategy` per kind, each returning a `FeeQuote`;
`_applicable` picks the rule, and the precedence is written once: the promotion
first, then the latest effective date, then the lower fee. `quote_fee` is what
`POST /payments/quote` and `pay_bill` both call, so a quote and a payment cannot
disagree.

## 3. State

**Problem.** A payment is in exactly one of eight states, and the brief's
section 2.5 fixes which moves are allowed. A wrong move is money: completing a
payment twice, or refunding one the biller received.

**The code before.** The design-level before is in the prompt log of 2026-11-25:
the AI's first state diagram drew a direct transition from `Unknown` to
`Refunded`, which is the one thing the brief forbids, because it refunds a
customer whose money the biller may be holding.

**Prompt and answer.** The diagram prompt asked for the section 2.5 table
exactly; the answer added the forbidden edge.

**Critique.** The correction was to make `Unknown` resolve to `Failed` first, by
a late refusal, a retry or reconciliation, and only then release the hold. The
same rule is now enforced in code, not in a diagram: `_require_state` refuses any
state that is not in the allowed set for the move, `_transition` writes the row
and its event together, and `InvalidTransition` rolls the block back. A second
answer for a settled payment is refused, which is what makes a duplicated
callback harmless (hard case 6).

**The code now.** `PaymentState` in `src/core/types.py`, and in
`src/core/payments.py` the guard, the transition, and the one place each state's
meaning is written (`apply_biller_outcome`, `reject_payment`, `release_hold`,
`_complete`).

## 4. Chain of Responsibility

**Problem.** Four checks decide whether a payment may start: the account is not
blocked, the velocity rule, the single-payment limit and the daily limit. The
order matters (a blocked account should not consume a velocity slot), and each
check needs different data.

**The code before.** This one is written into the module docstring of
`src/core/fraud.py`: before the chain, the daily and single-payment limits were
two `if` statements inside `payments.create_payment`, the velocity rule did not
exist at all (nothing ever wrote `customers.blocked_until`) and a block could
only be set with `psql`.

**Prompt and answer.** No dedicated prompt: the chain was built in review, in
PR #36, after the limits moved into `payment_limits` so an admin could change
them without a deploy. The prompt log records the fee work of the same day, not
this one.

**Critique.** The `if` statements were correct and unmaintainable: adding the
velocity rule to them would have made `create_payment` the place where the
payment's order of refusals is decided, next to the code that moves money. The
chain moves that decision to `build_chain` and lets each rule read what it needs.
Two decisions had to be made explicitly: every attempt counts toward velocity
(requirements ambiguity 2), and a refused payment leaves no row, so it cannot
feed the next count.

**The code now.** `FraudRule` with `set_next` and `handle`, four rules, and
`build_chain()` as the only place the order exists. `tests/test_fraud_chain.py`
reads the chain back and fails if the order changes or a rule is dropped.

## 5. Observer, and then a broker

**Problem.** A payment that completes, fails, or ends `Unknown` owes the customer
a message, on two channels. The payment path must not wait for a provider, and a
provider that is down must not be able to fail, roll back or delay a payment
(hard case 5).

**The code before.** The in-process notifier: `pay_bill` called `Notifier`, which
sent on a thread and kept its delivery records in a list on the instance. It is
still there and still injectable (`pay_bill(..., notifier=...)`), because the
hard-case-5 tests pass one.

**Prompt and answer.** The broker prompt of 2026-12-16 asked for a queue, a
worker with its own image, a delivery table whose attempts survive a restart, and
a payment path that still never blocks. The answer delivered that, with two
corrections during the work: the delivery store mapped the table's capitalised
states straight into a lower-case enum and failed on every row, and `deploy.sh`
was first written with a bash associative array that macOS's bash 3.2 does not
have.

**Critique.** Both corrections are the same class of mistake: code that was
plausible and had not been run against the thing it talks to (a real table, the
shell the deploy runs in). The honest part of that entry is the last line: Docker
was not available where the change was written, so the stack was not brought up
there, and the owner ran it on the machine that deploys.

**The code now.** `MessagePublisher` with `default_publisher()`: the broker when
`PAYLINK_BROKER_URL` is set (Compose always sets it), the in-process notifier
when it is not, so a test or a laptop run needs no RabbitMQ. `notify()` queues
and returns; the worker consumes, records the attempt in
`notification_deliveries`, and ends `SENT` or `UNDELIVERED` after four attempts.
