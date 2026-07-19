"""
Unit tests for the Payout Management System.

Run with:  python3 -m unittest test_payout_system.py -v
"""

import threading
import unittest
from decimal import Decimal

from payout_system import (
    PayoutManagementSystem,
    SaleStatus,
    WithdrawalLockedError,
    InsufficientFundsError,
    InvalidSaleStateError,
    DuplicateWebhookEventError,
)


class TestAdvancePayoutIdempotency(unittest.TestCase):
    """Rule A: a sale must never receive an advance twice, even under concurrent runs."""

    def test_running_job_twice_does_not_double_pay(self):
        sys_ = PayoutManagementSystem()
        sys_.add_user("u1", "User One")
        sys_.add_sale("u1", "brand_1", 100, sale_id="s1")

        sys_.process_advance_payouts()
        sys_.process_advance_payouts()  # run again — should be a no-op for s1

        self.assertEqual(sys_.users["u1"].withdrawable_balance, Decimal("10.00"))
        self.assertEqual(len(sys_.get_transactions("u1")), 1)

    def test_concurrent_advance_job_runs_are_still_idempotent(self):
        sys_ = PayoutManagementSystem()
        sys_.add_user("u1", "User One")
        sys_.add_sale("u1", "brand_1", 100, sale_id="s1")

        threads = [threading.Thread(target=sys_.process_advance_payouts) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        # Regardless of how many threads raced, only one advance should have posted.
        self.assertEqual(sys_.users["u1"].withdrawable_balance, Decimal("10.00"))
        self.assertEqual(len(sys_.get_transactions("u1")), 1)


class TestReconciliation(unittest.TestCase):
    """Rules B & C: approved -> earning minus advance; rejected -> clawback of advance."""

    def setUp(self):
        self.sys_ = PayoutManagementSystem()
        self.sys_.add_user("u1", "User One")

    def test_approved_sale_pays_remainder(self):
        sale = self.sys_.add_sale("u1", "brand_1", 30)
        self.sys_.process_advance_payouts()  # advance = 3.00
        result = self.sys_.reconcile_sale(sale.id, SaleStatus.APPROVED)
        self.assertEqual(result["adjustment"], "27.00")
        self.assertEqual(self.sys_.users["u1"].withdrawable_balance, Decimal("30.00"))

    def test_rejected_sale_claws_back_advance(self):
        sale = self.sys_.add_sale("u1", "brand_1", 50)
        self.sys_.process_advance_payouts()  # advance = 5.00
        result = self.sys_.reconcile_sale(sale.id, SaleStatus.REJECTED)
        self.assertEqual(result["adjustment"], "-5.00")
        self.assertEqual(self.sys_.users["u1"].withdrawable_balance, Decimal("0.00"))

    def test_rejection_after_withdrawal_can_push_balance_negative(self):
        sale = self.sys_.add_sale("u1", "brand_1", 50)
        self.sys_.process_advance_payouts()  # balance = 5.00
        self.sys_.initiate_withdrawal("u1", 5)  # balance = 0.00
        result = self.sys_.reconcile_sale(sale.id, SaleStatus.REJECTED)  # -5.00
        self.assertEqual(result["new_balance"], "-5.00")

    def test_cannot_reconcile_same_sale_twice(self):
        sale = self.sys_.add_sale("u1", "brand_1", 30)
        self.sys_.reconcile_sale(sale.id, SaleStatus.APPROVED)
        with self.assertRaises(InvalidSaleStateError):
            self.sys_.reconcile_sale(sale.id, SaleStatus.REJECTED)

    def test_worked_example_from_assignment_matches_exactly(self):
        # 3 pending sales of Rs 40 each -> advance Rs 4 each -> 1 rejected, 2 approved.
        #
        # NOTE on the assignment's numbers: the "Final Payout = Rs 68" in the
        # assignment is the SUM OF RECONCILIATION ADJUSTMENTS ONLY
        # (-4 + 36 + 36 = 68) -- money moved *during reconciliation*,
        # separate from the Rs 12 advance already paid out earlier.
        # The user's actual TOTAL balance across both phases is
        # 12 (advances) + 68 (reconciliation adjustments) = 80, which also
        # equals the simple check: the rejected sale nets Rs 0 total, and
        # each approved sale nets its full Rs 40 (0 + 40 + 40 = 80).
        # Both figures are asserted below.
        s1 = self.sys_.add_sale("u1", "brand_1", 40)
        s2 = self.sys_.add_sale("u1", "brand_1", 40)
        s3 = self.sys_.add_sale("u1", "brand_1", 40)
        advance_result = self.sys_.process_advance_payouts()

        r1 = self.sys_.reconcile_sale(s1.id, SaleStatus.REJECTED)
        r2 = self.sys_.reconcile_sale(s2.id, SaleStatus.APPROVED)
        r3 = self.sys_.reconcile_sale(s3.id, SaleStatus.APPROVED)

        # Matches the assignment's "Final Payout = Rs 68" (sum of adjustments)
        sum_of_adjustments = sum(Decimal(r["adjustment"]) for r in (r1, r2, r3))
        self.assertEqual(sum_of_adjustments, Decimal("68.00"))

        # Matches the total money the user ends up with overall (80.00)
        self.assertEqual(advance_result["total_advanced"], "12.00")
        self.assertEqual(self.sys_.users["u1"].withdrawable_balance, Decimal("80.00"))


class TestWithdrawalLock(unittest.TestCase):
    """Rule D: only one successful withdrawal per 24h window."""

    def setUp(self):
        self.sys_ = PayoutManagementSystem()
        self.sys_.add_user("u1", "User One")
        self.sys_.add_sale("u1", "brand_1", 100)
        self.sys_.process_advance_payouts()  # balance = 10.00

    def test_second_withdrawal_within_24h_is_blocked(self):
        self.sys_.initiate_withdrawal("u1", 5)
        with self.assertRaises(WithdrawalLockedError):
            self.sys_.initiate_withdrawal("u1", 5)

    def test_withdrawal_over_balance_is_rejected(self):
        with self.assertRaises(InsufficientFundsError):
            self.sys_.initiate_withdrawal("u1", 999)

    def test_concurrent_double_withdrawal_only_one_succeeds(self):
        results = {"success": 0, "blocked": 0}
        lock = threading.Lock()

        def attempt():
            try:
                self.sys_.initiate_withdrawal("u1", 5)
                with lock:
                    results["success"] += 1
            except (WithdrawalLockedError, InsufficientFundsError):
                with lock:
                    results["blocked"] += 1

        threads = [threading.Thread(target=attempt) for _ in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        # Balance is 10.00 and each withdrawal is 5.00 -> at most 2 can
        # succeed on funds grounds, but the 24h lock caps it at exactly 1.
        self.assertEqual(results["success"], 1)
        self.assertEqual(results["blocked"], 19)


class TestWebhookRecovery(unittest.TestCase):
    """Rule E: failed/cancelled/rejected payouts credit back and clear the lock."""

    def setUp(self):
        self.sys_ = PayoutManagementSystem()
        self.sys_.add_user("u1", "User One")
        self.sys_.add_sale("u1", "brand_1", 100)
        self.sys_.process_advance_payouts()  # balance = 10.00
        self.withdrawal = self.sys_.initiate_withdrawal("u1", 10)

    def test_failed_payout_restores_balance_and_clears_lock(self):
        self.sys_.handle_payout_webhook(self.withdrawal["payout_id"], "failed", event_id="e1")
        self.assertEqual(self.sys_.users["u1"].withdrawable_balance, Decimal("10.00"))
        self.assertIsNone(self.sys_.users["u1"].last_withdrawal_at)

    def test_duplicate_webhook_event_id_is_rejected(self):
        self.sys_.handle_payout_webhook(self.withdrawal["payout_id"], "failed", event_id="e1")
        with self.assertRaises(DuplicateWebhookEventError):
            self.sys_.handle_payout_webhook(self.withdrawal["payout_id"], "failed", event_id="e1")

    def test_user_can_retry_immediately_after_failure(self):
        self.sys_.handle_payout_webhook(self.withdrawal["payout_id"], "failed", event_id="e1")
        retry = self.sys_.initiate_withdrawal("u1", 10)  # would normally be locked; should succeed
        self.assertEqual(retry["status"], "initiated")


if __name__ == "__main__":
    unittest.main()
