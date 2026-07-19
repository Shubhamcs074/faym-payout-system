# User Payout Management System — Low-Level Design

## 1. Architecture Approach

**Chosen model: Ledger-Based State Machine (hybrid).**

Two architectural styles are commonly proposed for payout systems:

| Style | Description | Fit here |
|---|---|---|
| Pure aggregate calculation | Recompute a user's balance by summing every historical sale/adjustment row on each request | Simple, but doesn't scale — a user's balance query becomes O(n) over their full sales history, and it doesn't give you a clean audit trail of *why* the balance moved |
| Pure mutation ("wallet") | Keep a single `withdrawable_balance` column and mutate it in place on every event | Fast reads, but if that column is ever wrong (bug, race condition, gateway replay) there is no record to reconcile against — you can't answer "how did we get here?" |
| **Ledger + cached balance (this design)** | Every balance-affecting event (advance, reconciliation adjustment, withdrawal, webhook reversal) is written as an **immutable row** in a `transactions` table. `withdrawable_balance` on `users` is a **derived cache**, updated transactionally alongside the ledger row. | Gives O(1) balance reads *and* a full, replayable audit trail — which is non-negotiable once real money and clawbacks are involved. Each sale is also treated as a small state machine (`pending → approved/rejected`) with `advance_paid` as a guard flag. |

This matters specifically because of Rule C (clawbacks) and Rule E (failure recovery/reversals) — both are *adjustments to a state that already happened*, and being able to point at the exact ledger row that caused a balance change is the difference between a debuggable financial system and a black box.

**Consistency model:** Strong consistency (ACID, single relational DB) is required, not eventual consistency — this is money, not a social-media like counter. All balance mutations happen inside a single DB transaction together with their ledger row and any state-flag update, so a crash mid-operation can never leave `advance_paid = True` without a corresponding ledger entry, or vice versa.

---

## 2. Database Schema

```sql
-- ============================================================
-- users
-- ============================================================
CREATE TABLE users (
    id                    VARCHAR(36)     PRIMARY KEY,
    name                  VARCHAR(255)    NOT NULL,
    withdrawable_balance  DECIMAL(12, 2)  NOT NULL DEFAULT 0.00,  -- cached, derived from ledger
    last_withdrawal_at    TIMESTAMP       NULL,                    -- drives the 24h rule
    version               INTEGER         NOT NULL DEFAULT 0,      -- optimistic-lock guard (see §5 concurrency)
    created_at            TIMESTAMP       NOT NULL DEFAULT NOW()
);

-- ============================================================
-- sales  (one row per affiliate sale)
-- ============================================================
CREATE TABLE sales (
    id                    VARCHAR(36)     PRIMARY KEY,
    user_id               VARCHAR(36)     NOT NULL REFERENCES users(id),
    brand                 VARCHAR(100)    NOT NULL,
    earning               DECIMAL(12, 2)  NOT NULL CHECK (earning >= 0),
    status                VARCHAR(10)     NOT NULL DEFAULT 'pending'
                              CHECK (status IN ('pending', 'approved', 'rejected')),
    advance_paid          BOOLEAN         NOT NULL DEFAULT FALSE,  -- Rule A idempotency guard
    advance_amount_paid   DECIMAL(12, 2)  NOT NULL DEFAULT 0.00,
    reconciled_at         TIMESTAMP       NULL,
    created_at            TIMESTAMP       NOT NULL DEFAULT NOW()
);

-- Advance-payout job scans exactly this shape → composite index makes the scan cheap.
CREATE INDEX idx_sales_pending_no_advance
    ON sales (status, advance_paid) WHERE status = 'pending' AND advance_paid = FALSE;

CREATE INDEX idx_sales_user_id ON sales (user_id);

-- ============================================================
-- transactions  (append-only ledger — the source of truth)
-- ============================================================
CREATE TABLE transactions (
    id            VARCHAR(36)     PRIMARY KEY,
    user_id       VARCHAR(36)     NOT NULL REFERENCES users(id),
    sale_id       VARCHAR(36)     NULL REFERENCES sales(id),       -- null for pure withdrawals
    type          VARCHAR(20)     NOT NULL
                      CHECK (type IN ('advance', 'reconciliation', 'withdrawal', 'reversal')),
    amount        DECIMAL(12, 2)  NOT NULL,  -- signed: +credit / -debit
    balance_after DECIMAL(12, 2)  NOT NULL,  -- snapshot for auditability
    created_at    TIMESTAMP       NOT NULL DEFAULT NOW()
);

CREATE INDEX idx_transactions_user_id ON transactions (user_id, created_at);

-- ============================================================
-- payouts  (external-facing settlement attempts, e.g. bank transfer / UPI)
-- ============================================================
CREATE TABLE payouts (
    id               VARCHAR(36)     PRIMARY KEY,
    user_id          VARCHAR(36)     NOT NULL REFERENCES users(id),
    transaction_id   VARCHAR(36)     NOT NULL REFERENCES transactions(id),
    amount           DECIMAL(12, 2)  NOT NULL,
    status           VARCHAR(10)     NOT NULL DEFAULT 'initiated'
                         CHECK (status IN ('initiated', 'completed', 'failed', 'cancelled')),
    gateway_event_id VARCHAR(100)    NULL UNIQUE,  -- webhook idempotency (Rule E replay protection)
    created_at       TIMESTAMP       NOT NULL DEFAULT NOW()
);

CREATE INDEX idx_payouts_status ON payouts (status);
```

**Why a separate `transactions` (ledger) and `payouts` (settlement) table?** A `transaction` is an internal bookkeeping fact ("user's balance changed by X because of Y"). A `payout` is an external fact ("we asked a bank/UPI gateway to move money and it may fail independently of our internal ledger"). Conflating them makes webhook replay handling and reconciliation much harder to reason about.

---

## 3. Class Design & REST API

### Class model (see `payout_system.py` for full implementation)

```
User            — id, name, withdrawable_balance, last_withdrawal_at, version
Sale            — id, user_id, brand, earning, status, advance_paid, advance_amount_paid
Transaction     — immutable ledger row (type, amount, balance_after)
Payout          — external settlement attempt tied to a Transaction
PayoutManagementSystem
    ├── add_user / add_sale
    ├── process_advance_payouts()      → Rule A
    ├── reconcile_sale()               → Rules B & C
    ├── initiate_withdrawal()          → Rule D
    └── handle_payout_webhook()        → Rule E
```

### REST Endpoints

| Method | Path | Description | Request Body | Response |
|---|---|---|---|---|
| `POST` | `/api/v1/sales` | Create a new pending sale | `{ "user_id": "john_doe", "brand": "brand_1", "earning": 40.00 }` | `201 { "sale_id": "...", "status": "pending" }` |
| `POST` | `/api/v1/sales/advance-payout` | Cron/admin-triggered: pay 10% advance on all eligible pending sales | *(none — batch job)* | `200 { "processed": 12, "total_advanced": 48.00 }` |
| `POST` | `/api/v1/admin/reconcile` | **[Admin-auth required]** Transition a sale to approved/rejected and post the adjustment | `{ "sale_id": "123", "status": "approved" \| "rejected" }` | `200 { "sale_id": "123", "adjustment": 27.00, "new_balance": 71.00 }` |
| `POST` | `/api/v1/users/{user_id}/withdraw` | User-initiated withdrawal, subject to the 24h rule | `{ "amount": 50.00 }` | `200 { "payout_id": "...", "status": "initiated" }` / `429` if locked / `422` if insufficient funds |
| `POST` | `/api/v1/payouts/{payout_id}/webhook` | Gateway callback for settlement status | `{ "event_id": "evt_9f2a", "status": "failed" \| "cancelled" \| "completed" }` | `200 { "payout_id": "...", "status": "failed", "reversed": true }` |
| `GET` | `/api/v1/users/{user_id}/balance` | Current withdrawable balance | — | `200 { "withdrawable_balance": 71.00, "last_withdrawal_at": "..." }` |
| `GET` | `/api/v1/users/{user_id}/transactions` | Full ledger history for audit/support | — | `200 { "transactions": [ ... ] }` |

Notes:
- `/admin/reconcile` is annotated as requiring an authenticated admin role (RBAC middleware) — not implemented in the take-home script, but called out because a payout-adjusting endpoint must never be publicly callable.
- Withdrawal returns `429 Too Many Requests` (not a generic error) when the 24h lock is active — semantically correct HTTP status for rate limiting.
- The webhook endpoint requires a unique `event_id` — this is what makes it safe against gateway retries (see §5).

---

## 4. Edge Cases & Concurrency Management

**Race condition — double withdrawal at the same millisecond.**
Two concurrent requests to `/withdraw` for the same user could both read `last_withdrawal_at = None` before either writes. The implementation uses an **optimistic concurrency `version` column** on `users`: the update statement is conditioned on `WHERE id = ? AND version = ?`, and only one of the two concurrent requests' `UPDATE` will match a row (the other gets 0 rows affected and retries/fails). This is cheaper than row-level pessimistic locking (`SELECT ... FOR UPDATE`) for a system where withdrawal conflicts are the exception, not the norm. In the accompanying script this is simulated with a `threading.Lock` per user, since the script runs in-process rather than against a live DB.

**Webhook replay (duplicate delivery).**
Payment gateways commonly retry webhooks until they get a 2xx response, which means the same "failed" event can arrive twice. The `gateway_event_id UNIQUE` constraint on `payouts`, combined with checking the payout's current status before acting, means a replayed webhook is a no-op on the second delivery rather than double-crediting the user.

**Negative balance after clawback.**
If a user already withdrew an advance and the underlying sale is later rejected, the clawback can legitimately push `withdrawable_balance` negative. This is allowed by design (see §6) rather than blocked — blocking it would mean the platform absorbs fraud/return risk instead of the user, and would let users withdraw advances they know are shaky with zero consequence.

**Partial reconciliation reordering.**
Sales are reconciled independently and in any order — the schema does not assume a sale can only be reconciled after siblings from the same batch. Each `reconcile_sale()` call is a fully self-contained transaction. A sale that is not `pending` cannot be reconciled again (guarded by status check), preventing double-adjustment.

**Idempotency of the advance-payout job itself.**
Rule A is enforced at the row level (`advance_paid` flag checked and set inside the same transaction as the ledger write and balance increment), not at the job level — so even if the cron job is accidentally triggered twice concurrently, each sale can only be advanced once because the second transaction's conditional update matches zero rows.

---

## 5. Design Decisions & Trade-offs

| Decision | Rationale | Trade-off accepted |
|---|---|---|
| `Decimal` over `float` for all money fields | IEEE-754 floats introduce rounding error on repeated arithmetic (`0.1 + 0.2 != 0.3`) — unacceptable for financial ledgers | Slightly more verbose code (explicit `Decimal("0.10")` instead of `0.10`) |
| Ledger (`transactions`) as source of truth, `withdrawable_balance` as a cache | O(1) reads for the hot path (checking balance before withdrawal) while retaining full auditability | Extra write on every balance-affecting event; requires the cache and ledger to be updated atomically in the same DB transaction |
| Negative balances allowed | Prevents a fraud gap where a user withdraws all advances then always disputes/returns to avoid clawback consequences | Requires the business to treat negative balance as a receivable and net it against future approved sales — needs a collections policy for users who go permanently negative (e.g. churned users) |
| Optimistic locking (`version` column) over pessimistic row locks for withdrawals | Withdrawal contention is rare (one user, occasional double-tap/retry) — pessimistic locks would serialize all withdrawal traffic across all users if implemented carelessly at the table level | Requires client-side retry logic on version-mismatch failures |
| Separate `payouts` (external gateway state) from `transactions` (internal ledger) | Keeps "did our ledger move" and "did the bank actually send money" as independently auditable facts | One more join when answering "why is this payout still initiated" |
| Admin reconciliation is single-sale, not batch | Matches the real-world workflow (admin reviews and reconciles items as returns windows close, not all-at-once) | Bulk reconciliation of thousands of sales requires N calls or a separate batch endpoint layered on top later |
