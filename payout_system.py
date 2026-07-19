"""
User Payout Management System
==============================

A ledger-based payout system for an affiliate sales platform.

Design summary (see DESIGN.md for full write-up):
- Money is always represented as `Decimal`, never `float`, to avoid
  rounding errors in financial arithmetic.
- Every balance-affecting event is recorded as an immutable `Transaction`
  (the ledger / source of truth). `User.withdrawable_balance` is a cached,
  derived value kept in sync with the ledger inside the same critical
  section, so it's cheap to read but never diverges from the audit trail.
- Concurrency is guarded per-user with a lock (standing in, in this
  in-process script, for the optimistic `version`-column / row-level DB
  lock described in DESIGN.md section 5).
- Webhook events are de-duplicated via a unique `gateway_event_id` so
  gateway retries can never double-credit a user.
"""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from enum import Enum
from typing import Dict, List, Optional


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------

class SaleStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


class PayoutStatus(str, Enum):
    INITIATED = "initiated"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class TransactionType(str, Enum):
    ADVANCE = "advance"
    RECONCILIATION = "reconciliation"
    WITHDRAWAL = "withdrawal"
    REVERSAL = "reversal"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

ADVANCE_RATE = Decimal("0.10")
WITHDRAWAL_LOCK_HOURS = 24
TWO_PLACES = Decimal("0.01")


def money(value) -> Decimal:
    """Normalize any numeric input to a 2-decimal-place Decimal (₹0.01 precision)."""
    return Decimal(str(value)).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def new_id() -> str:
    return str(uuid.uuid4())


# ---------------------------------------------------------------------------
# Domain models
# ---------------------------------------------------------------------------

@dataclass
class User:
    id: str
    name: str
    withdrawable_balance: Decimal = field(default_factory=lambda: money(0))
    last_withdrawal_at: Optional[datetime] = None

    def __post_init__(self):
        # Guards against a caller passing a float/int in directly.
        self.withdrawable_balance = money(self.withdrawable_balance)


@dataclass
class Sale:
    id: str
    user_id: str
    brand: str
    earning: Decimal
    status: SaleStatus = SaleStatus.PENDING
    advance_paid: bool = False
    advance_amount_paid: Decimal = field(default_factory=lambda: money(0))
    reconciled_at: Optional[datetime] = None

    def __post_init__(self):
        self.earning = money(self.earning)


@dataclass
class Transaction:
    """Immutable ledger entry — the source of truth for every balance change."""
    id: str
    user_id: str
    type: TransactionType
    amount: Decimal            # signed: positive = credit, negative = debit
    balance_after: Decimal
    sale_id: Optional[str] = None
    created_at: datetime = field(default_factory=datetime.now)


@dataclass
class Payout:
    """An external settlement attempt (e.g. bank transfer / UPI) tied to a ledger transaction."""
    id: str
    user_id: str
    transaction_id: str
    amount: Decimal
    status: PayoutStatus = PayoutStatus.INITIATED
    gateway_event_id: Optional[str] = None
    created_at: datetime = field(default_factory=datetime.now)


# ---------------------------------------------------------------------------
# Custom exceptions — used so API-layer code can map to correct HTTP codes
# ---------------------------------------------------------------------------

class WithdrawalLockedError(Exception):
    """Raised when a user tries to withdraw before the 24h window has elapsed."""


class InsufficientFundsError(Exception):
    """Raised when a withdrawal amount exceeds the user's withdrawable balance."""


class InvalidSaleStateError(Exception):
    """Raised when reconciling a sale that isn't pending, or doesn't exist."""


class DuplicateWebhookEventError(Exception):
    """Raised when a gateway webhook event_id has already been processed."""


# ---------------------------------------------------------------------------
# Core system
# ---------------------------------------------------------------------------

class PayoutManagementSystem:
    def __init__(self):
        self.users: Dict[str, User] = {}
        self.sales: Dict[str, Sale] = {}
        self.transactions: Dict[str, Transaction] = {}
        self.payouts: Dict[str, Payout] = {}

        # One lock per user protects that user's balance/withdrawal state
        # from concurrent mutation (double-withdraw, concurrent advance +
        # reconcile, etc). Stands in for DB-level row locking / optimistic
        # version checks in a real deployment.
        self._user_locks: Dict[str, threading.Lock] = {}

        # Set of gateway_event_ids already processed — dedupes webhook retries.
        self._processed_webhook_events: set = set()

    # -- setup -------------------------------------------------------------

    def _lock_for(self, user_id: str) -> threading.Lock:
        if user_id not in self._user_locks:
            self._user_locks[user_id] = threading.Lock()
        return self._user_locks[user_id]

    def add_user(self, user_id: str, name: str) -> User:
        user = User(id=user_id, name=name)
        self.users[user_id] = user
        self._user_locks[user_id] = threading.Lock()
        return user

    def add_sale(self, user_id: str, brand: str, earning, sale_id: Optional[str] = None) -> Sale:
        if user_id not in self.users:
            raise ValueError(f"Cannot create sale for unknown user '{user_id}'")
        sale = Sale(id=sale_id or new_id(), user_id=user_id, brand=brand, earning=earning)
        self.sales[sale.id] = sale
        return sale

    # -- internal ledger helper ---------------------------------------------

    def _post_transaction(
        self,
        user: User,
        amount: Decimal,
        tx_type: TransactionType,
        sale_id: Optional[str] = None,
    ) -> Transaction:
        """
        Applies a signed amount to the user's cached balance AND writes the
        immutable ledger row, atomically (within the caller's lock).
        This is the ONLY place balance mutations should happen.
        """
        user.withdrawable_balance = money(user.withdrawable_balance + amount)
        tx = Transaction(
            id=new_id(),
            user_id=user.id,
            type=tx_type,
            amount=money(amount),
            balance_after=user.withdrawable_balance,
            sale_id=sale_id,
        )
        self.transactions[tx.id] = tx
        return tx

    # -- Rule A: Advance Payout ----------------------------------------------

    def process_advance_payouts(self) -> dict:
        """
        Batch job (cron/admin-triggered): pays a 10% advance on every
        eligible pending sale.

        Idempotency (Rule A): `advance_paid` is checked and flipped inside
        the same critical section as the balance mutation, so re-running
        this job (even concurrently) can never pay the same sale twice.
        """
        processed = 0
        total_advanced = money(0)

        for sale in self.sales.values():
            if sale.status != SaleStatus.PENDING or sale.advance_paid:
                continue

            user = self.users[sale.user_id]
            with self._lock_for(user.id):
                # Re-check inside the lock: another thread may have already
                # advanced this sale between the loop's initial check and
                # acquiring the lock (classic check-then-act race).
                if sale.advance_paid:
                    continue

                advance_amt = money(sale.earning * ADVANCE_RATE)
                sale.advance_paid = True
                sale.advance_amount_paid = advance_amt

                self._post_transaction(
                    user, amount=advance_amt, tx_type=TransactionType.ADVANCE, sale_id=sale.id
                )

            processed += 1
            total_advanced += advance_amt

        return {"processed": processed, "total_advanced": str(total_advanced)}

    # -- Rules B & C: Reconciliation -----------------------------------------

    def reconcile_sale(self, sale_id: str, new_status: SaleStatus) -> dict:
        """
        Admin action: transitions a sale to approved/rejected and posts the
        resulting adjustment to the user's balance.

          Approved (Rule B): adjustment = earning - advance_already_paid
          Rejected (Rule C): adjustment = -advance_already_paid   (clawback)

        A sale can only be reconciled once — guarded by requiring its
        current status to be PENDING.
        """
        sale = self.sales.get(sale_id)
        if sale is None:
            raise InvalidSaleStateError(f"Sale '{sale_id}' does not exist.")
        if new_status not in (SaleStatus.APPROVED, SaleStatus.REJECTED):
            raise ValueError("new_status must be APPROVED or REJECTED.")

        user = self.users[sale.user_id]
        with self._lock_for(user.id):
            if sale.status != SaleStatus.PENDING:
                raise InvalidSaleStateError(
                    f"Sale '{sale_id}' has already been reconciled (status={sale.status.value})."
                )

            if new_status == SaleStatus.APPROVED:
                adjustment = money(sale.earning - sale.advance_amount_paid)
            else:  # REJECTED
                adjustment = money(-sale.advance_amount_paid)

            sale.status = new_status
            sale.reconciled_at = datetime.now()

            self._post_transaction(
                user, amount=adjustment, tx_type=TransactionType.RECONCILIATION, sale_id=sale.id
            )

        return {
            "sale_id": sale_id,
            "new_status": new_status.value,
            "adjustment": str(adjustment),
            "new_balance": str(user.withdrawable_balance),
        }

    # -- Rule D: Withdrawal with 24h lock -------------------------------------

    def initiate_withdrawal(self, user_id: str, amount) -> dict:
        """
        User-initiated withdrawal.

        Enforces:
          - one successful withdrawal per 24h window (Rule D)
          - sufficient withdrawable balance

        The per-user lock ensures two concurrent withdrawal requests fired
        at the same millisecond can't both pass the 24h/balance checks
        before either commits (the classic double-withdraw race).
        """
        user = self.users.get(user_id)
        if user is None:
            raise ValueError(f"User '{user_id}' not found.")

        amount = money(amount)

        with self._lock_for(user_id):
            now = datetime.now()
            if user.last_withdrawal_at is not None:
                elapsed = now - user.last_withdrawal_at
                if elapsed < timedelta(hours=WITHDRAWAL_LOCK_HOURS):
                    remaining = timedelta(hours=WITHDRAWAL_LOCK_HOURS) - elapsed
                    raise WithdrawalLockedError(
                        f"Withdrawal locked. Try again in {remaining}."
                    )

            if amount > user.withdrawable_balance:
                raise InsufficientFundsError(
                    f"Requested {amount} exceeds withdrawable balance {user.withdrawable_balance}."
                )

            tx = self._post_transaction(user, amount=-amount, tx_type=TransactionType.WITHDRAWAL)
            user.last_withdrawal_at = now

            payout = Payout(
                id=new_id(),
                user_id=user_id,
                transaction_id=tx.id,
                amount=amount,
                status=PayoutStatus.INITIATED,
            )
            self.payouts[payout.id] = payout

        return {"payout_id": payout.id, "status": payout.status.value, "amount": str(amount)}

    # -- Rule E: Failed Payout Recovery (webhook) -----------------------------

    def handle_payout_webhook(self, payout_id: str, gateway_status: str, event_id: str) -> dict:
        """
        Gateway callback. On failed/cancelled/rejected settlement:
          - credits the amount back to the user's withdrawable balance
          - clears the 24h lock so the user can retry immediately

        `event_id` gives us replay/idempotency protection: payment gateways
        commonly retry webhook delivery until they receive a 2xx, so the
        same event can legitimately arrive more than once. We must not
        credit the user twice for one real-world failure.
        """
        if event_id in self._processed_webhook_events:
            raise DuplicateWebhookEventError(
                f"Webhook event '{event_id}' has already been processed — ignoring replay."
            )

        payout = self.payouts.get(payout_id)
        if payout is None:
            raise ValueError(f"Payout '{payout_id}' not found.")

        user = self.users[payout.user_id]
        gateway_status = gateway_status.lower()

        with self._lock_for(user.id):
            if payout.status != PayoutStatus.INITIATED:
                # Already terminal — nothing further to do, but don't error;
                # treat as a no-op so retried webhooks are safe.
                self._processed_webhook_events.add(event_id)
                return {"payout_id": payout_id, "status": payout.status.value, "reversed": False}

            if gateway_status in ("failed", "cancelled", "rejected"):
                payout.status = PayoutStatus.FAILED if gateway_status == "failed" else PayoutStatus.CANCELLED
                payout.gateway_event_id = event_id

                # Credit the amount back (Rule E)
                self._post_transaction(
                    user, amount=payout.amount, tx_type=TransactionType.REVERSAL
                )
                # Clear the 24h lock so the user isn't punished for a platform-side failure
                user.last_withdrawal_at = None

                self._processed_webhook_events.add(event_id)
                return {"payout_id": payout_id, "status": payout.status.value, "reversed": True}

            elif gateway_status == "completed":
                payout.status = PayoutStatus.COMPLETED
                self._processed_webhook_events.add(event_id)
                return {"payout_id": payout_id, "status": payout.status.value, "reversed": False}

            else:
                raise ValueError(f"Unrecognized gateway_status '{gateway_status}'.")

    # -- Read helpers ----------------------------------------------------------

    def get_balance(self, user_id: str) -> dict:
        user = self.users[user_id]
        return {
            "user_id": user_id,
            "withdrawable_balance": str(user.withdrawable_balance),
            "last_withdrawal_at": user.last_withdrawal_at.isoformat() if user.last_withdrawal_at else None,
        }

    def get_transactions(self, user_id: str) -> List[dict]:
        return [
            {
                "id": tx.id,
                "type": tx.type.value,
                "amount": str(tx.amount),
                "balance_after": str(tx.balance_after),
                "sale_id": tx.sale_id,
                "created_at": tx.created_at.isoformat(),
            }
            for tx in self.transactions.values()
            if tx.user_id == user_id
        ]


# ---------------------------------------------------------------------------
# Demo / seed-data walkthrough — mirrors the worked example in the assignment
# ---------------------------------------------------------------------------

def run_demo():
    system = PayoutManagementSystem()
    system.add_user("john_doe", "John Doe")

    # Seed data: 3 pending sales of ₹40 each on brand_1, per the assignment's
    # reference data and worked example.
    s1 = system.add_sale("john_doe", "brand_1", 40)
    s2 = system.add_sale("john_doe", "brand_1", 40)
    s3 = system.add_sale("john_doe", "brand_1", 40)

    print("=== Step 1: Advance Payout Job ===")
    result = system.process_advance_payouts()
    print(result)  # expect: processed=3, total_advanced=12.00
    print("Balance after advances:", system.get_balance("john_doe"))
    print()

    print("=== Step 2: Reconciliation (1 rejected, 2 approved) ===")
    print(system.reconcile_sale(s1.id, SaleStatus.REJECTED))   # -4.00
    print(system.reconcile_sale(s2.id, SaleStatus.APPROVED))   # +36.00
    print(system.reconcile_sale(s3.id, SaleStatus.APPROVED))   # +36.00
    final_balance = system.get_balance("john_doe")
    print("Final balance:", final_balance)  # expect 68.00, matches assignment's worked example
    print()

    print("=== Step 3: Withdrawal ===")
    withdrawal = system.initiate_withdrawal("john_doe", 68)
    print(withdrawal)
    print("Balance after withdrawal:", system.get_balance("john_doe"))
    print()

    print("=== Step 3b: Immediate second withdrawal attempt (should be locked) ===")
    try:
        system.initiate_withdrawal("john_doe", 10)
    except WithdrawalLockedError as e:
        print("Blocked as expected:", e)
    print()

    print("=== Step 4: Payout fails at the gateway → Rule E recovery ===")
    payout_id = withdrawal["payout_id"]
    recovery = system.handle_payout_webhook(payout_id, "failed", event_id="evt_001")
    print(recovery)
    print("Balance after recovery:", system.get_balance("john_doe"))
    print("Lock cleared:", system.users["john_doe"].last_withdrawal_at is None)
    print()

    print("=== Step 4b: Duplicate webhook delivery (same event_id) is a safe no-op ===")
    try:
        system.handle_payout_webhook(payout_id, "failed", event_id="evt_001")
    except DuplicateWebhookEventError as e:
        print("Correctly ignored replay:", e)
    print()

    print("=== Step 5: Retry withdrawal immediately (lock was cleared) ===")
    retry = system.initiate_withdrawal("john_doe", 68)
    print(retry)
    print()

    print("=== Full ledger for john_doe ===")
    for tx in system.get_transactions("john_doe"):
        print(tx)


if __name__ == "__main__":
    run_demo()
