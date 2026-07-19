# User Payout Management System

A ledger-based Low-Level Design (LLD) for managing affiliate-sale advance payouts,
admin reconciliation, user withdrawals, and failed-payout recovery.

## Contents

| File | Description |
|---|---|
| `DESIGN.md` | Full LLD writeup: architecture, database schema, class design, API endpoints, edge cases, and trade-offs |
| `payout_system.py` | Self-contained, runnable Python implementation (no external dependencies) |
| `test_payout_system.py` | Unit tests covering all business rules and concurrency edge cases |

## Requirements

- Python 3.8+
- No third-party packages required (standard library only: `dataclasses`, `decimal`, `threading`, `uuid`, `datetime`, `enum`)

## Running the demo

```bash
python3 payout_system.py
```

This walks through the assignment's worked example end-to-end: seeding 3 pending
sales of ₹40 each, running the advance payout job, reconciling (1 rejected, 2
approved), withdrawing, simulating a failed gateway webhook, and retrying the
withdrawal — printing the full transaction ledger at the end.

## Running the tests

```bash
python3 -m unittest test_payout_system.py -v
```

13 tests, including:
- Advance payout idempotency (single-threaded and under 10 concurrent job runs)
- Reconciliation math for both approved and rejected paths, including negative-balance clawback
- 24-hour withdrawal lock, including a 20-thread concurrent stress test (exactly 1 withdrawal should succeed)
- Failed-payout recovery and webhook replay/idempotency protection

## Key design points

- **Money is always `Decimal`**, never `float`, to avoid floating-point rounding errors on financial data.
- **Ledger-based, not pure mutation.** Every balance change is recorded as an immutable `Transaction` row; `withdrawable_balance` is a cache kept in sync with it. See `DESIGN.md` §1 for why.
- **Idempotency is enforced at the row level**, inside the same critical section as the balance write, so the advance-payout job and reconciliation are both safe to re-run or race.
- **Webhook replay protection** via a unique `gateway_event_id`, since payment gateways commonly retry delivery.

Full rationale for every decision is in `DESIGN.md`.
