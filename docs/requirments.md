# PayLink Requirements Pack (Phase 1)

Status: DRAFT for author review. Based on the PayLink Year Work Project Student Brief, sections 2 to 3.
Stack (already in the repository): Python 3.13, FastAPI, PostgreSQL 16, Docker Compose, GitHub Actions.

This document describes the planned system, not the current implementation.

## 1. Problem summary

People in Egypt pay many bills: electricity, water, mobile credit, internet. Each biller has its own system, format and speed. PayLink is a backend that lets a customer, or an agent at a terminal, pay any of these bills from one wallet.

The hard part is money safety. A payment must never be charged twice, never be charged when the biller did not receive it, and never take a balance below zero. Billers fail, answer late, answer twice, or answer by file the next day. PayLink must hold the money first, call the biller, and then either finish the charge or release the hold. When it is not sure what happened, it must keep the money held and check again later.

The system must also make adding a new biller cheap, survive a biller outage without stopping other billers, and handle the busiest day of the month.

## 2. Stakeholders

| Stakeholder | Interest |
|---|---|
| Customer (basic or verified) | Pay bills fast from a wallet, see balance and history, get clear results and receipts. |
| Agent | Pay on behalf of customers at a terminal and earn commission (40% of the fee). |
| Support employee | Search a payment, see its full history, block and unblock accounts, review reconciliation differences. |
| Admin | Manage billers, services, fees and limits without redeploying, view daily totals. |
| PayLink management | No double charges, no lost money, regulatory trust, low cost to add billers. |
| Billers (ElectroCo, AquaCo, TopUpNet, NetCo) | Receive each payment once, with a unique reference. |
| Regulators / auditors | Complete audit trail of money movements and admin actions. |
| Instructors / TA | Graded deliverables on the phase-1 tag. |

## 3. Business rules (from brief 2.6, kept in configuration)

| Rule | Value |
|---|---|
| Daily limit | 5,000 EGP basic, 30,000 EGP verified |
| Single payment | min 5 EGP, max 10,000 EGP |
| Fee, electricity and water | fixed 2.50 EGP |
| Fee, mobile top-up | 1.5% of amount, minimum 1 EGP |
| Fee, internet | 2 EGP up to 200 EGP, 4 EGP above |
| Promotion | fee 0 for one chosen biller between configurable start and end dates |
| Agent commission | 40% of the service fee, credited on completion |
| Velocity | more than 5 payments in 60 s blocks the account for 10 min |
| Biller timeout | 10 s for live billers, then payment becomes Unknown |
| Unknown retries | re-query after 1, 5, 15 min, then wait for reconciliation |
| Notification retry | 3 retries, then marked undelivered |
| Money type | exact decimal, never floating point |

## 4. User stories

Priority uses MoSCoW. Each story maps to a brief requirement (FR-n). Acceptance criteria are Given/When/Then.

### Accounts and Wallet

**US-01 Register (FR-1, Must).** As a new customer, I want to register so that I can use PayLink.
- Given a valid phone number and password, When I register, Then an account and an empty wallet are created with verification level Basic.
- Given a phone number that is already registered, When I register, Then the request is rejected with a clear reason and no second account is created.

**US-02 Upgrade verification (FR-2, Should).** As a customer, I want to be upgraded to Verified so that my limits are higher.
- Given a Basic customer with approved verification, When support or admin upgrades the account, Then the level becomes Verified and the daily limit becomes 30,000 EGP.
- Given a Basic customer, When no approval exists, Then the level stays Basic.

**US-03 View balance and history (FR-3, Must).** As a customer, I want to see available and held balance and my transactions.
- Given a wallet with a hold in progress, When I view my wallet, Then available and held balances are shown separately and their sum equals the total.
- Given past ledger entries, When I request history, Then entries are listed newest first with type, amount and time.

**US-04 Top up by card (FR-4, Must).** As a customer, I want to top up my wallet with a simulated card.
- Given a valid simulated card and amount, When I top up, Then a ledger credit is created and the available balance increases by that amount.
- Given a declined simulated card, When I top up, Then no ledger entry is created and I see the reason.

**US-05 Top up by agent cash (FR-4, Must).** As a customer, I want an agent to top up my wallet with cash.
- Given an agent with enough wallet balance, When the agent records a cash top-up for me, Then my wallet is credited and the agent's wallet is debited by the same amount through two ledger entries.
- Given an agent with insufficient balance, When the agent records the top-up, Then it is rejected.

**US-06 Ledger-based balances (FR-5, Must).** As the business, I want every balance change recorded in the ledger so that balances can be proved.
- Given any money movement, When it completes, Then at least one ledger entry exists with amount, direction, reason and reference.
- Given a wallet, When its balance is computed, Then it equals the sum of its ledger entries and no code path overwrites a balance directly.

### Biller Catalog

**US-07 Manage billers (FR-6, Must).** As an admin, I want to add, edit and disable billers and services.
- Given an admin, When I add a biller with its services and input fields, Then it appears in the catalog.
- Given a disabled biller, When a customer lists billers, Then the disabled biller is not offered and payments to it are rejected.

**US-08 List billers (FR-7, Must).** As a customer, I want to see billers and what input each needs.
- Given active billers, When I list them, Then each shows its services and required fields (for example meter number or phone number) and min and max amounts.

### Payment Processing

**US-09 Bill inquiry (FR-8, Must).** As a customer, I want to see the amount, fee and total before I pay.
- Given a valid meter number for ElectroCo, When I run an inquiry, Then I see the bill amount, the fee and the total (for example 350.00 + 2.50 = 352.50 EGP).
- Given a biller without live inquiry (NetCo), When I request an inquiry, Then I am told the amount must be entered by me.

**US-10 Pay a bill (FR-9, Must).** As a customer, I want to pay a bill from my wallet.
- Given enough available balance and passing fraud checks, When I pay, Then funds are held, the biller is called with a unique reference, and on confirmation the payment becomes Completed and the hold becomes a final charge.
- Given a completed payment, Then the fee is credited to PayLink fee income.

**US-11 Idempotent payment (FR-10, Must).** As a customer on a slow network, I want repeated requests not to charge me twice.
- Given a payment request with idempotency key K already processed, When the same key and body arrive again, Then the original result is returned and no new hold or ledger entry is made.
- Given the same key with a different body, When it arrives, Then it is rejected as a conflict.

**US-12 Enforced life cycle (FR-11, Must).** As the business, I want payments to move only through allowed states.
- Given a payment in any state, When an event arrives, Then only transitions in the state table of the brief (section 2.5) are accepted.
- Given a payment in Completed, Rejected or Refunded, When any event arrives, Then the state does not change.

**US-13 Hold and release (FR-12, Must).** As a customer, I want my money held safely and returned if the payment fails.
- Given a payment that passed checks, When the hold is created, Then available balance drops and held balance rises by the total in one atomic step before the biller is called.
- Given the biller refuses, When the payment becomes Failed, Then the hold is released to available balance and the payment becomes Refunded.

**US-14 Timeout becomes Unknown (FR-13, Must).** As a customer, I want to be told my payment is processing when the biller is slow.
- Given a live biller that does not answer within 10 seconds, When the timeout expires, Then the payment becomes Unknown, money stays held and I am told it is being processed.
- Given an Unknown payment, When 1, 5 and 15 minutes pass, Then the biller is re-queried at each point.
- Given an Unknown payment, Then it is never refunded automatically until the system is sure the biller did not receive it.

**US-15 Async callback (FR-14, Must).** As the system, I want to accept TopUpNet callbacks and ignore duplicates.
- Given a payment accepted by TopUpNet, When a "success" callback arrives, Then the payment becomes Completed once.
- Given the same callback arrives again, Then it is ignored and logged and nothing changes.

**US-16 Multiple biller formats (FR-15, Must).** As the business, I want ElectroCo, AquaCo and TopUpNet supported.
- Given a payment to each biller, When processed, Then each works through its own adapter (REST JSON, SOAP-style XML, async REST JSON) behind one common interface.
- Given AquaCo rejects an amount above the bill, Then the payment becomes Failed with a mapped, clear reason.

**US-17 NetCo batch (FR-15, Could).** As the business, I want NetCo payments sent as a daily file.
- Given payments queued for NetCo, When the daily batch runs, Then one CSV is produced with every queued payment once.
- Given the result file arrives the next morning, Then each payment becomes Completed or Failed accordingly.

### Fees and Commissions

**US-18 Fee calculation (FR-16, Must).** As a customer, I want the correct fee for each biller type.
- Given electricity or water, Then the fee is 2.50 EGP.
- Given a top-up of 50 EGP, Then the fee is 1.5% with a 1 EGP minimum (1.00 EGP).
- Given internet 200 EGP, Then the fee is 2 EGP; given 201 EGP, Then 4 EGP.
- Given a promotion active for a biller, When the date is inside its range, Then the fee is 0.

**US-19 Agent payment and commission (FR-17, Should).** As an agent, I want to pay for a customer and earn commission.
- Given a completed agent payment with fee 2.50 EGP, When it completes, Then 1.00 EGP (40%) is credited to the agent wallet by a ledger entry.
- Given the payment fails, Then no commission is credited.

### Fraud Checks

**US-20 Limits (FR-18, Must).** As the business, I want payments over the limits rejected.
- Given a payment under 5 EGP or over 10,000 EGP, When I pay, Then it is Rejected with the reason.
- Given a Basic account that has paid 4,900 EGP today, When I pay 200 EGP, Then it is Rejected for exceeding the 5,000 EGP daily limit.

**US-21 Velocity rule (FR-19, Should).** As the business, I want rapid-fire payments blocked.
- Given 5 payments in 60 seconds, When a sixth arrives, Then the account is blocked for 10 minutes and the payment is Rejected.
- Given 10 minutes have passed, Then the account can pay again.

### Support and Admin

**US-22 Search payments (FR-20, Must).** As support, I want to find a payment by reference and see its history.
- Given a payment reference, When I search, Then I see its state, every transition with time and reason, and related ledger entries.

**US-23 Block and unblock (FR-21, Should).** As support, I want to block and unblock an account.
- Given a blocked account, When the customer tries to pay, Then the payment is Rejected as blocked.
- Given support unblocks the account, Then payments are allowed again and the action is audited.

**US-24 Edit fees and limits (FR-24, Should).** As an admin, I want to change fees and limits without redeploying.
- Given a changed fee value, When a new payment is made, Then the new fee applies and existing payments keep their original fee.

**US-25 Audit log (FR-25, Must).** As an auditor, I want every money movement and admin action recorded.
- Given any money movement or admin action, Then an audit record exists with who, when and why and cannot be edited through the API.

**US-26 Admin totals (FR-28, Could).** As an admin, I want daily totals.
- Given a day of activity, When I request totals, Then I see payments, fees earned, commissions paid and failures per biller.

### Notifications

**US-27 Notify on result (FR-22, Must).** As a customer, I want an SMS and a push message when my payment completes or fails.
- Given a completed or failed payment, Then both messages are sent, with a clear reason on failure.

**US-28 Notification retry (FR-23, Should).** As the business, I want failed messages retried.
- Given the SMS provider is down, When a payment completes, Then the payment stays Completed, the SMS is retried 3 times and then marked undelivered.

### Reconciliation and Refunds

**US-29 Reconciliation report (FR-26, Should).** As support, I want a nightly report from the settlement file.
- Given a settlement file, When reconciliation runs, Then every difference is listed (in file but not Completed, Completed but not in file, amount mismatch).
- Given the file lists a payment PayLink has as Failed, Then it is flagged for support review and not changed automatically.
- Given a payment still Unknown and absent from the file, Then it becomes Failed and eligible for refund.

**US-30 Customer refund request (FR-27, Could).** As a customer, I want to ask for a refund of a completed payment.
- Given a Completed payment, When I request a refund, Then a request is created for support.
- Given support approves, Then the money is returned through ledger entries and the action is audited.

## 5. Non-functional requirements (measurable)

| ID | Quality | Target | How it is measured |
|---|---|---|---|
| NFR-1 | Correctness | 0 double charges and 0 negative balances in duplicate and concurrency tests | Automated tests for hard cases 1 and 4 |
| NFR-2 | Performance | 100 payments per second sustained for 1 minute against mock billers | Load test script, results in report |
| NFR-3 | Resilience | A biller outage does not block payments to other billers | Test: one mock biller down, others succeed |
| NFR-4 | Modifiability | Adding a biller touches only Biller Integration and configuration | Diff review of a new-biller change (hard case 8) |
| NFR-5 | Auditability | 100% of money movements have an audit record | Test comparing ledger entries to audit records |
| NFR-6 | Testability | At least 70% line coverage on domain logic | Coverage gate in CI |
| NFR-7 | Timeliness | Live biller timeout 10 s; customer told "processing" | Test with 12 s ElectroCo (hard case 2) |

## 6. Ambiguities found and decisions

The brief also asks for the questions the AI asked. Add your own AI-session questions to this section before submitting. The items below are ambiguities found while reading the brief.

| # | Ambiguity | Decision (proposed) |
|---|---|---|
| 1 | Does the 5 to 10,000 EGP limit apply to the bill amount or the total with fee? | Apply to the bill amount. The daily limit counts the total charged (amount plus fee). |
| 2 | Does a Rejected payment count toward the daily limit and velocity rule? | Rejected payments do not count toward the daily limit. Every attempt counts toward velocity. |
| 3 | Brief says Failed goes to Refunded when the hold is released. Is the release automatic? | Yes, automatic for Failed. Never automatic for Unknown. |
| 4 | Is a customer refund of a Completed payment (FR-27) a state change? | Completed is final per 2.5, so a refund is a separate refund record with ledger entries, not a payment transition. Marked Could. |
| 5 | Is the promotion fee 0 for all customers of the chosen biller? | Yes, for all payments to that biller inside the date range. |
| 6 | Can an agent be a customer too? | An agent has a wallet and a role. Agent commission credits the agent wallet. Treat agent as a separate role, not a customer level. |
| 7 | What does "verified" require? | Out of scope to verify identity. Support or admin sets the level. |
| 8 | Which service does the fee income belong to? | One PayLink fee-income wallet, with a ledger entry per payment. |
| 9 | Is NetCo mandatory? | Optional per FR-15. Kept as a Could story. |
| 10 | Currency and rounding | EGP only, two decimals, exact decimal type, round half up on the fee. |
| 11 | Which timeout applies to TopUpNet? | The 10 s timeout applies to the initial "accepted" reply. The final result arrives by callback. Unknown applies if no callback after the retry window. |
| 12 | Phase 2 change: ElectroCo v2 (piasters, signed requests) | Money stays in EGP decimals inside the core. Conversion and signing live only in the ElectroCo adapter. |

## 7. Traceability

| Brief requirement | Stories |
|---|---|
| FR-1 to FR-5 | US-01 to US-06 |
| FR-6, FR-7 | US-07, US-08 |
| FR-8 to FR-13 | US-09 to US-14 |
| FR-14, FR-15 | US-15 to US-17 |
| FR-16, FR-17 | US-18, US-19 |
| FR-18, FR-19 | US-20, US-21 |
| FR-20, FR-21, FR-24, FR-25, FR-28 | US-22 to US-26 |
| FR-22, FR-23 | US-27, US-28 |
| FR-26, FR-27 | US-29, US-30 |
