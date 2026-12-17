"""Run with python -B -m unittest discover from this directory."""

from pathlib import Path
import tempfile
import unittest

if __package__:
    from .ledger import ACCOUNT, KEEP, Ledger, balance, order
else:
    from ledger import ACCOUNT, KEEP, Ledger, balance, order


DAY = 20261216
OLD = order("BUY", 5, 100, DAY)


class PaperTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "paper.db"
        self.open()

    def open(self):
        self.l = Ledger(self.path)
        self.addCleanup(self.l.db.close)

    def start(self, held=8, available=1000, orders=None, sellable=None):
        self.assertTrue(self.l.reconcile(account=ACCOUNT, since=DAY, complete=True,
                                         held=held, available=available, orders=orders or {},
                                         sellable=held if sellable is None else sellable))
        self.l.control(True)

    def issue(self):
        return self.l.issue(self.l.read()["latest"] + 1, DAY, 100)

    def submit(self, target, *, ticket=None, **options):
        args = dict(target=target, price=100, cap=100, now=99, allowed=True)
        return self.l.submit(ticket or self.issue(), **{**args, **options})

    def test_keep_max_exposure_and_add_only_missing_seven(self):
        self.start(orders={"old": OLD})
        self.assertEqual(self.submit(KEEP), "KEEP")
        self.assertEqual(self.submit(None), "INVALID")
        self.assertEqual(balance(self.l.read())["max_held"], 13)
        self.assertEqual(self.submit(20), "BUY")
        self.assertEqual(self.l.read()["orders"]["demo-3"]["qty"], 7)

    def test_cancel_then_fill_two_before_confirmation(self):
        self.start(orders={"old": OLD})
        self.assertEqual(self.submit(10), "CANCEL")
        self.assertTrue(self.l.report("old", 2, "OPEN"))
        self.assertEqual(self.submit(10), "WAIT")
        self.assertEqual(balance(self.l.read())["reserved"], 300)
        self.assertTrue(self.l.report("old", 2, "CANCELLED"))
        self.assertEqual(self.submit(10), "KEEP")
        self.assertEqual(balance(self.l.read())["reserved"], 0)

    def test_flat_target_rejected_cancel_keeps_reservation(self):
        self.start(held=0, orders={"old": OLD})
        self.assertEqual(self.submit(0), "CANCEL")
        self.assertTrue(self.l.report("old", 0, "CANCEL_REJECTED"))
        self.assertTrue(self.l.read()["locked"])
        self.assertEqual(balance(self.l.read())["reserved"], 500)

    def test_external_is_never_cancelled(self):
        self.start(orders={"ext": dict(OLD, owner="external")})
        self.assertEqual(self.submit(0), "EXTERNAL")
        self.assertEqual(self.l.read()["commands"], [])

    def test_sell_pending_and_opposite(self):
        self.start(orders={"sale": order("SELL", 4, 100, DAY)}, sellable=4)
        self.assertEqual(self.submit(9), "CANCEL")
        self.assertEqual(balance(self.l.read())["sellable"], 4)
        self.assertTrue(self.l.report("sale", 1, "CANCELLED"))
        self.assertEqual(self.submit(0), "SELL")
        self.assertEqual(balance(self.l.read())["sellable"], 0)

    def test_snapshot_first_and_reverse_reports(self):
        self.start(orders={"old": OLD})
        self.start(held=13, orders={"old": dict(OLD, filled=5, status="FILLED")})
        for qty, status in [(5, "FILLED"), (2, "OPEN"), (5, "FILLED")]:
            self.assertTrue(self.l.report("old", qty, status))
        s = self.l.read()
        self.assertEqual((s["held"], s["cash"]), (13, 1000))
        self.assertFalse(self.l.report("old", 4, "CANCELLED"))
        self.assertTrue(self.l.read()["locked"])

    def test_incomplete_wrong_account_or_mismatched_snapshot_locks(self):
        self.start(orders={"old": OLD})
        snapshot = dict(account=ACCOUNT, since=DAY, complete=True, held=8, available=1000,
                        sellable=8, orders={"old": OLD})
        for modifier in [dict(account="other"), dict(complete=False), dict(held=13),
                         dict(orders={}), dict(available=500), dict(sellable=7)]:
            self.assertFalse(self.l.reconcile(**{**snapshot, **modifier}))
            self.assertTrue(self.l.read()["locked"])
            self.assertEqual(self.l.read()["held"], 8)
            self.assertTrue(self.l.reconcile(**snapshot))
            self.assertFalse(self.l.read()["enabled"])

    def test_restart_after_attempt_before_ack(self):
        self.start(held=0)
        self.assertEqual(self.submit(5), "BUY")
        self.assertEqual(self.submit(5), "WAIT")
        old = self.l
        self.open()
        with self.assertRaises(RuntimeError):
            old.control(True)
        with self.assertRaises(ValueError):
            self.l.control(True)
        self.assertFalse(self.l.reconcile(account=ACCOUNT, since=DAY+1, complete=True,
                                          held=0, available=1000, sellable=0, orders={}))
        self.assertEqual(balance(self.l.read())["reserved"], 500)
        self.start(held=5, available=500, orders={"demo-1": dict(OLD, filled=5, status="FILLED")})
        self.assertEqual(self.submit(5), "KEEP")
        self.assertEqual(len(self.l.read()["commands"]), 1)

    def test_restart_during_cancel_needs_final_evidence(self):
        self.start(orders={"old": OLD})
        self.assertEqual(self.submit(10), "CANCEL")
        self.open()
        snapshot = dict(account=ACCOUNT, since=DAY, complete=True, held=10, sellable=10,
                        available=1000, orders={"old": dict(OLD, filled=2)})
        self.assertFalse(self.l.reconcile(**snapshot))
        self.assertEqual(balance(self.l.read())["reserved"], 500)
        self.start(held=10, available=1300, orders={"old": dict(OLD, filled=2, status="CANCELLED")})
        self.assertEqual(self.submit(10), "KEEP")

    def test_concurrent_proposals_cannot_spend_cash_twice(self):
        self.start(held=0, available=1000000)
        first, second = self.issue(), self.issue()
        self.assertEqual(self.submit(7, ticket=first, price=100000), "STALE")
        self.assertEqual(self.submit(7, ticket=second, price=100000), "BUY")
        self.assertTrue(self.l.report("demo-2", 0, "OPEN"))
        self.assertEqual(self.submit(14, price=100000), "CASH")
        self.assertEqual(balance(self.l.read())["available"], 300000)

    def test_pause_config_sequence_ledger_and_expiry_fences(self):
        self.start(orders={"old": OLD})
        t = self.issue()
        self.l.control(False)
        self.l.control(True)
        self.assertEqual(self.submit(20, ticket=t), "STALE")
        t = self.issue()
        self.l.control(True, new_config=True)
        self.assertEqual(self.submit(20, ticket=t), "STALE")
        t = self.issue()
        newer = self.issue()
        self.assertEqual(self.submit(20, ticket=t), "STALE")
        self.assertTrue(self.l.report("old", 1, "OPEN"))
        self.assertEqual(self.submit(20, ticket=newer), "STALE")
        self.assertEqual(self.submit(20, now=100), "STALE")
        self.assertEqual(self.submit(20, allowed=False), "BLOCKED")
        self.assertEqual(self.l.read()["commands"], [])

    def test_no_double_subtraction_and_two_cash_requests(self):
        self.start(held=0, available=2860000, orders={"old": dict(OLD, price=90000)})
        self.assertEqual(balance(self.l.read())["available"], 2860000)
        ticket = self.issue()
        self.assertEqual(self.submit(12, ticket=ticket, price=300000), "BUY")
        self.assertEqual(self.submit(12, ticket=ticket, price=300000), "STALE")
        self.assertTrue(self.l.report("demo-1", 0, "OPEN"))
        self.assertEqual(self.submit(19, price=300000), "CASH")
        self.assertEqual(balance(self.l.read())["available"], 760000)

    def test_cap_rejects_increase_without_inventing_a_sale(self):
        self.start(held=60)
        self.assertEqual(self.submit(65, cap=55), "LIMIT")
        self.assertEqual(self.submit(55, cap=55, allowed=False), "BLOCKED")
        self.assertEqual(self.submit(55, cap=55), "SELL")
        self.assertEqual(self.l.read()["commands"][0]["value"], 5)
        self.assertTrue(self.l.report("demo-3", 0, "OPEN"))
        self.assertEqual(self.submit(65, cap=55), "LIMIT")
        self.assertEqual(self.l.read()["orders"]["demo-3"]["status"], "OPEN")

    def test_forced_reduction_is_explicit_and_cannot_increase(self):
        self.start(held=15)
        self.assertEqual(self.submit(20, force_reason="breach"), "INVALID")
        self.assertEqual(self.submit(10, force_reason="breach"), "SELL")
        self.assertEqual(self.l.read()["commands"][0]["force_reason"], "breach")
