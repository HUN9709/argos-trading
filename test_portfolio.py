from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest

if __package__:
    from .portfolio import Portfolio
else:
    from portfolio import Portfolio


A, B = "005930", "000660"


def clock():
    return datetime(2026, 12, 17, 1, 30, tzinfo=timezone.utc)


def approve():
    return True


class PortfolioTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "모의 계좌.sqlite"
        self.p = Portfolio(self.path, 1_000_000, clock=clock)
        self.addCleanup(lambda: self.p.close())

    def reopen(self):
        self.p.close()
        self.p = Portfolio(self.path, clock=clock)

    def submit(self, key, symbol=A, action="buy", qty=1, price=100_000,
               *, reserve=False, version=None, allowed=approve, **kw):
        method = self.p.reserve if reserve else self.p.trade
        return method(symbol, action, qty, price, request_id=key,
                      expected_version=self.p.snapshot()["version"] if version is None else version,
                      allowed=allowed, **kw)

    def test_two_assets_share_one_cash_balance_across_restarts(self):
        self.submit("a", qty=3)
        before = self.submit("b", B, qty=2, price=300_000)
        self.assertEqual(before["cash"], 100_000)
        self.assertEqual(before["positions"], {A: 3, B: 2})
        self.assertEqual(before["receipts"][-1]["timestamp"], "2026-12-17T10:30:00.000+09:00")
        self.reopen()
        self.assertEqual(self.p.snapshot(), before)
        with self.assertRaises(ValueError):
            self.submit("c", B, price=300_000)
        after = self.submit("s", A, "sell", qty=2, price=110_000)
        self.assertEqual((after["cash"], after["realized"]), (320_000, 20_000))
        self.assertEqual(after["cost_basis"], {A: 100_000, B: 600_000})
        self.assertEqual((after["count"], after["version"]), (3, 3))

    def test_two_connections_compete_for_cash_without_overbooking(self):
        both = threading.Barrier(2, timeout=5)

        def reserve(symbol):
            with closing(Portfolio(self.path)) as other:
                version = other.snapshot()["version"]
                both.wait()
                try:
                    other.reserve(symbol, "buy", 7, 100_000, request_id=symbol,
                                  expected_version=version, allowed=approve)
                except ValueError:
                    return False
                return True

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(reserve, (A, B)))
        self.assertEqual(sum(results), 1)
        loser = (A, B)[results.index(False)]
        with self.assertRaises(ValueError):
            self.submit(loser, loser, qty=7, reserve=True)
        after = self.p.snapshot()
        self.assertEqual((after["reserved"], after["available"]), (700_000, 300_000))
        self.assertEqual((after["version"], after["count"]), (1, 0))

    def test_partial_fills_then_cancel_are_reproducible(self):
        def replay(account, restart):
            account.reserve(A, "buy", 5, 100_000, request_id="a",
                            expected_version=0, allowed=approve)
            first = account.fill("a", 2, 95_000, fill_id="1", fee=100)
            self.assertEqual((first["reserved"], first["available"]), (300_000, 509_900))
            if restart:
                self.reopen()
                account = self.p
                self.assertEqual(account.snapshot(), first)
            account.fill("a", 1, 99_000, fill_id="2")
            return account.cancel("a")

        with closing(Portfolio(":memory:", 1_000_000, clock=clock)) as memory:
            expected = replay(memory, False)
        actual = replay(self.p, True)
        # Independent portfolios have different durable identities but identical economics.
        self.assertNotEqual(actual["account_id"], expected["account_id"])
        expected["account_id"] = actual["account_id"]
        self.assertEqual(actual, expected)
        self.assertEqual(expected["available"], 710_900)
        self.assertEqual(expected["reserved"], 0)
        self.assertEqual(expected["positions"][A], 3)
        self.reopen()
        self.assertEqual(self.p.cancel("a"), expected)
        with self.assertRaises(ValueError):
            self.p.fill("a", 1, 90_000, fill_id="late")

    def test_replay_deduplicates_orders_and_fills_and_rejects_conflicts(self):
        self.submit("one")
        self.submit("two", B, reserve=True)
        final = self.p.fill("two", 1, 95_000, fill_id="fill")
        self.reopen()
        self.assertEqual(self.submit("one", version=0), final)
        self.assertEqual(self.submit("two", B, reserve=True, version=1), final)
        self.assertEqual(self.p.fill("two", 1, 95_000, fill_id="fill"), final)
        for conflict in (lambda: self.submit("one", B),
                         lambda: self.submit("one", fee=1),
                         lambda: self.submit("one", reserve=True),
                         lambda: self.p.fill("two", 1, 90_000, fill_id="fill"),
                         lambda: self.p.cancel("two")):
            with self.assertRaises(ValueError):
                conflict()
        self.assertEqual(self.p.snapshot(), final)

    def test_pending_buys_count_towards_cap_and_sell_orders_hold_shares(self):
        self.submit("a", qty=5, price=100)
        self.submit("b", qty=5, price=100, reserve=True)
        with self.assertRaises(ValueError):
            self.submit("over", qty=1, price=100)
        with self.assertRaises(ValueError):
            self.submit("opposite", action="sell")
        self.p.cancel("b")
        self.submit("s", action="sell", qty=4, reserve=True)
        with self.assertRaises(ValueError):
            self.submit("over", action="sell", qty=2)
        partial = self.p.fill("s", 2, 120_000, fill_id="sell")
        self.assertEqual(partial["sellable"][A], 1)
        self.reopen()
        self.assertEqual(self.p.cancel("s")["sellable"][A], 3)

    def test_fees_and_fractional_average_cost_preserve_every_won(self):
        self.submit("a", qty=3, price=100, fee=2)
        first = self.submit("b", action="sell", price=110, fee=1)
        self.assertEqual(first["cost_basis"][A], 202)
        self.assertEqual(first["realized"], 9)
        last = self.submit("c", action="sell", qty=2, price=90, fee=3)
        self.assertEqual(last["cost_basis"][A], 0)
        self.assertEqual((last["realized"], last["fees"]), (-16, 6))
        self.assertEqual(last["cash"], last["initial_cash"] - 16)

    def test_bad_fill_cannot_consume_another_orders_reserve(self):
        self.submit("a", qty=7, reserve=True)
        before = self.submit("b", B, qty=3, reserve=True)
        for qty, price, fee in ((1, 100_000, 1), (1, 100_001, 0), (8, 100_000, 0)):
            with self.assertRaises(ValueError):
                self.p.fill("a", qty, price, fee=fee, fill_id="rejected")
        self.assertEqual(self.p.snapshot(), before)

    def test_invalid_input_and_revoked_permission_do_not_change_ledger(self):
        before = self.p.snapshot()
        for kw in (dict(symbol="１２３４５６"), dict(symbol="ABC"), dict(price=True),
                   dict(qty=0), dict(qty=1.0), dict(fee=-1), dict(action="live"),
                   dict(version=False), dict(version=1), dict(price=2**60),
                   dict(allowed=lambda: False), dict(allowed=True), dict(allowed=lambda: 1)):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                self.submit("a", **kw)
        self.reopen()
        self.assertEqual(self.p.snapshot(), before)

    def test_process_exit_before_commit_rolls_back_order_and_cash(self):
        before = self.submit("first")
        child = """import os, sys
from portfolio import Portfolio
p = Portfolio(sys.argv[1])
p.trade('005930', 'buy', 1, 10, request_id='crash', expected_version=1,
        allowed=lambda: os._exit(42))"""
        proc = subprocess.run([sys.executable, "-B", "-c", child, str(self.path)],
                              cwd=Path(__file__).resolve().parent, timeout=15)
        self.assertEqual(proc.returncode, 42)
        self.reopen()
        self.assertEqual(self.p.snapshot(), before)

    def test_limited_recent_history_preserves_total_count(self):
        with closing(Portfolio(":memory:")) as p:
            for i in range(54):
                state = p.trade(A, "sell" if i % 2 else "buy", 1, 1, request_id=str(i),
                                expected_version=i, allowed=approve)
        self.assertEqual(state["count"], 54)
        self.assertEqual([r["id"] for r in state["receipts"]], list(range(5, 55)))

    def test_foreign_database_or_missing_account_never_gets_reset(self):
        other = self.path.with_name("another.db")
        with closing(sqlite3.connect(other)) as db:
            db.execute("CREATE TABLE existing (id int)")
        with self.assertRaises(sqlite3.DatabaseError):
            Portfolio(other)
        self.p.db.execute("DELETE FROM account")
        with self.assertRaises(sqlite3.DatabaseError):
            self.reopen()
