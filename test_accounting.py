"""Settlement, migration, order recovery and cross-account reconciliation."""
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest

if __package__:
    from .portfolio import APPLICATION_ID, SCHEMA, Portfolio
else:
    from portfolio import APPLICATION_ID, SCHEMA, Portfolio


A = "005930"
B = "000660"


def clock():
    # Thursday in Seoul.
    return datetime(2026, 12, 16, 16, 30, tzinfo=timezone.utc)


def allowed():
    return True


class AccountingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "paper.sqlite"
        self.p = Portfolio(self.path, 1_000_000, clock=clock)
        self.addCleanup(lambda: self.p.close())

    def restart(self):
        self.p.close()
        self.p = Portfolio(self.path, clock=clock)

    def submit(self, key, action="buy", qty=1, price=100_000, *, symbol=A, pending=False, **options):
        method = self.p.reserve if pending else self.p.trade
        return method(symbol, action, qty, price, request_id=key, allowed=allowed,
                      expected_version=self.p.snapshot()["version"], **options)

    def test_turnover_and_valuation_without_double_counting_costs(self):
        self.p.move_cash(200_000, request_id="deposit", expected_version=0)
        start = self.submit("buy", qty=3, fee_bps=10, tax_bps=20)
        self.assertEqual(start["day"], "2026-12-17")
        self.assertEqual((start["cash"], start["fees"], start["taxes"]), (899_700, 300, 0))
        self.assertEqual(start["cost_basis"][A], 300_300)
        self.submit("sell", "sell", 1, 120_000, fee_bps=10, tax_bps=20)
        self.p.move_cash(-20_000, request_id="withdrawal", expected_version=3)
        tick = self.p.snapshot({A: 105_000})
        self.assertEqual((tick["profit"], tick["daily_profit"]), (29_340, 29_340))
        self.assertEqual((tick["realized"], tick["fees"], tick["taxes"]), (19_540, 420, 240))
        self.assertEqual((tick["daily_flow"], tick["net_flow"]), (180_000, 180_000))
        self.assertEqual(tick["settlements"], [
            {"day": "2026-12-21", "buy": 300_300, "sell": 119_640, "net": -180_660}])
        self.assertEqual(tick["receipts"][1]["tax"], 240)
        closed = self.p.advance_day({A: 105_000}, expected_version=4)
        self.assertEqual((closed["daily_fees"], closed["daily_taxes"], closed["daily_flow"]),
                         (0, 0, 0))
        self.assertEqual(closed["previous_close"], 1_209_340)
        self.assertEqual(closed["daily"], [
            dict(day="2026-12-17", equity=1_209_340, net_flow=180_000, profit=29_340,
                 fees=420, taxes=240)])
        self.restart()
        self.assertEqual(closed, self.p.snapshot())
        self.p.move_cash(111, request_id="next", expected_version=5)
        marked = self.p.snapshot({A: 104_000})
        self.assertEqual((marked["daily_profit"], marked["profit"]), (-2_000, 27_340))
        self.assertEqual(marked["net_flow"], 180_111)

    def test_sale_settlement_skips_weekend_and_does_not_pay_twice(self):
        self.submit("buy", qty=10)
        self.submit("sell", "sell", qty=10)
        today = self.p.snapshot()
        self.assertEqual(today["cash"], 1_000_000)
        self.assertEqual((today["withdrawable"], today["unsettled"]), (0, 1_000_000))
        self.assertEqual(today["settlements"][0]["net"], 0)
        with self.assertRaises(ValueError):
            self.p.move_cash(-1, request_id="early", expected_version=2)
        tomorrow = self.p.advance_day({}, expected_version=2)
        self.assertEqual((tomorrow["day"], tomorrow["withdrawable"]), ("2026-12-18", 0))
        due = self.p.advance_day({}, expected_version=3)
        self.assertEqual((due["day"], due["withdrawable"]), ("2026-12-21", 1_000_000))
        self.assertEqual(due["settlements"], [])
        self.assertEqual(due["cash"], today["cash"])
        end = self.p.move_cash(-1_000_000, request_id="paid", expected_version=4)
        self.assertEqual(end["cash"], 0)
        self.assertEqual(self.p.snapshot({})["daily_profit"], 0)

    def test_day_rollover_is_atomic_and_does_not_invent_returns(self):
        self.submit("buy")
        before = self.p.snapshot()
        for prices, target in (({}, None), ({A: True}, None), ({A: 80_000}, "2026-12-16")):
            with self.assertRaises(ValueError):
                self.p.advance_day(prices, expected_version=1, to_day=target)
        self.assertEqual(self.p.snapshot(), before)
        rolled = self.p.advance_day({A: 90_000}, expected_version=1, to_day="2026-12-22")
        self.assertEqual([d["day"] for d in rolled["daily"]],
                         ["2026-12-17", "2026-12-18", "2026-12-21"])
        self.assertEqual([d["profit"] for d in rolled["daily"]], [-10_000, 0, 0])
        self.assertEqual(rolled, self.p.advance_day({A: 90_000}, expected_version=1,
                                                    to_day="2026-12-22"))
        self.assertEqual(self.p.snapshot({A: 90_000})["daily_profit"], 0)

    def test_idempotent_cash_entries_and_reservations_limit_withdrawals(self):
        first = self.p.move_cash(100, request_id="move", expected_version=0)
        self.restart()
        self.assertEqual(first, self.p.move_cash(100, request_id="move", expected_version=0))
        before = self.submit("hold", qty=9, fee_bps=10, pending=True)
        self.assertEqual((before["reserved"], before["withdrawable"]), (900_900, 99_200))
        with self.assertRaises(ValueError):
            self.submit("move")
        for amount, key in ((1, "move"), (1, "hold"), (-99_201, "high"),
                            (0, "zero"), (True, "bool"), (0.5, "invalid")):
            with self.assertRaises(ValueError):
                self.p.move_cash(amount, request_id=key, expected_version=2)
        self.assertEqual(self.p.snapshot(), before)
        after = self.p.move_cash(-99_200, request_id="ok", expected_version=2)
        self.assertEqual(after["available"], 0)
        self.assertEqual([m["amount"] for m in after["movements"]], [100, -99_200])

    def test_partial_fill_during_cancellation_restores_fees_and_releases_only_remainder(self):
        self.submit("limit", qty=4, price=100_500, fee_bps=10, tax_bps=20, pending=True)
        self.p.fill("limit", 1, 99_900, fill_id="1", expected_version=1)
        state = self.p.request_cancel("limit", expected_version=2)
        self.assertEqual(state["open_orders"][0]["status"], "CANCELLING")
        self.assertEqual(state["reserved"], 301_801)
        self.assertEqual(state["fees"], 99)
        self.restart()
        self.assertEqual(self.p.request_cancel("limit"), state)
        late = self.p.fill("limit", 1, 100_500, fill_id="2", expected_version=3)
        self.assertEqual(late["reserved"], 201_201)
        self.assertEqual(late["fees"], 199)
        self.assertEqual(late["open_orders"][0]["status"], "CANCELLING")
        self.restart()
        with self.assertRaises(ValueError):
            self.p.cancel("limit", expected_version=3)
        end = self.p.cancel("limit", expected_version=4)
        self.assertEqual((end["available"], end["positions"][A]), (799_401, 2))
        self.assertEqual(end["open_orders"], [])
        self.assertEqual(end, self.p.fill("limit", 1, 100_500, fill_id="2"))
        self.assertEqual(end, self.p.cancel("limit"))

    def test_full_fill_beats_cancel(self):
        self.submit("open", pending=True)
        self.p.request_cancel("open")
        self.p.fill("open", 1, 100_000, fill_id="late")
        with self.assertRaises(ValueError):
            self.p.cancel("open")
        self.assertEqual(self.p.snapshot()["positions"], {A: 1})

    def test_external_orders_reserve_funds_but_cannot_be_cancelled_by_strategy(self):
        state = self.submit("external", pending=True, owner="external", qty=3)
        self.assertEqual(state["reserved"], 300_000)
        self.restart()
        with self.assertRaises(ValueError):
            self.p.request_cancel("external")
        with self.assertRaises(ValueError):
            self.p.cancel("external")
        with self.assertRaises(ValueError):
            self.submit("own", symbol=A)
        with self.assertRaises(ValueError):
            self.submit("unaffordable", symbol=B, qty=8)
        self.assertEqual(self.p.snapshot(), state)
        self.submit("other", symbol=B)
        last = self.p.fill("external", 3, 99_000, fill_id="e1")
        self.assertEqual(last["receipts"][-1]["owner"], "external")
        self.assertEqual(last["positions"], {A: 3, B: 1})

    def test_unknown_blocks_new_writes_until_verified_and_never_resubmits(self):
        initial = self.submit("unknown", pending=True, unknown=True, fee_bps=10)
        self.assertEqual(initial["open_orders"][0]["status"], "UNKNOWN")
        self.restart()
        self.assertEqual(self.submit("unknown", pending=True, unknown=True, fee_bps=10), initial)
        for attempt in (lambda: self.p.request_cancel("unknown"),
                        lambda: self.p.cancel("unknown"),
                        lambda: self.p.fill("unknown", 1, 99_000, fill_id="1"),
                        lambda: self.submit("new", symbol=B),
                        lambda: self.p.move_cash(1, request_id="dep", expected_version=1),
                        lambda: self.p.confirm("unknown", verified=1),
                        lambda: self.p.confirm("unknown", verified=True, expected_version=0)):
            with self.assertRaises(ValueError):
                attempt()
        self.assertEqual(self.p.snapshot(), initial)
        with closing(Portfolio(":memory:", 1_000_000, clock=clock)) as independent:
            independent.reserve(A, "buy", 1, 100_000, request_id="unknown", fee_bps=10,
                                allowed=allowed, expected_version=0)
            digest = independent.statement()["digest"]
        self.assertNotEqual(self.p.statement()["digest"], digest)
        self.assertEqual(self.p.statement(normalize_unknown=True)["digest"], digest)
        confirmed = self.p.confirm("unknown", verified=True, expected_version=1)
        self.assertEqual(self.p.statement()["digest"], digest)
        self.assertEqual(confirmed["reserved"], initial["reserved"])
        self.assertEqual(confirmed["open_orders"][0]["status"], "OPEN")
        self.assertEqual(self.p.confirm("unknown", verified=True), confirmed)
        self.assertEqual(self.p.fill("unknown", 1, 100_000, fill_id="only")["count"], 1)

    def test_conflicting_reports_and_invalid_rates_have_no_effect(self):
        self.submit("buy")
        before = self.submit("sell", "sell", pending=True, fee_bps=10, tax_bps=20)
        for options in (dict(tax=1), dict(fee=1), dict(expected_version=1), dict(expected_version=True)):
            with self.assertRaises(ValueError):
                self.p.fill("sell", 1, 110_000, fill_id="late", **options)
        for options in (dict(tax=1), dict(fee_bps=-1), dict(tax_bps=True), dict(fee_bps=10_001),
                        dict(owner="system"), dict(pending=True, unknown=1)):
            with self.assertRaises(ValueError):
                self.submit("bad", symbol=B, **options)
        self.assertEqual(before, self.p.snapshot())
        result = self.p.fill("sell", 1, 110_000, fill_id="late")
        self.assertEqual(result["taxes"], 220)
        with self.assertRaises(ValueError):
            self.p.fill("sell", 1, 110_001, fill_id="late")
        self.assertEqual(self.p.snapshot(), result)

    def test_before_commit_read_is_atomic_and_failure_leaves_no_trace(self):
        expected = self.p.statement()
        self.p.db.execute("CREATE TABLE journal (digest TEXT)")

        def reject(state):
            self.assertEqual(state["version"], 1)
            digest = self.p.statement(normalize_unknown=True)["digest"]
            self.assertNotEqual(digest, expected["digest"])
            self.p.db.execute("INSERT INTO journal VALUES (?)", (digest,))
            raise RuntimeError("gateway down")

        self.p.before_commit = reject
        with self.assertRaises(RuntimeError):
            self.submit("rejected")
        self.restart()
        self.assertEqual(self.p.statement(), expected)
        self.assertIsNone(self.p.db.execute("SELECT * FROM journal").fetchone())

    def test_digest_includes_events_older_than_ui_history(self):
        for index in range(52):
            self.submit(str(index), "sell" if index % 2 else "buy")
        before = self.p.snapshot()
        statement = self.p.statement()
        self.assertEqual(statement["fills"], 52)
        self.assertEqual(len(before["receipts"]), 50)
        self.p.db.execute("UPDATE fills SET fill_id='altered' WHERE id=1")
        self.assertEqual(self.p.snapshot(), before)
        self.assertNotEqual(self.p.statement()["digest"], statement["digest"])


class MigrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "legacy.db"
        with closing(sqlite3.connect(self.path)) as db:
            db.execute(f"PRAGMA application_id={APPLICATION_ID}")
            db.execute("PRAGMA user_version=1")
            for statement in SCHEMA:
                db.execute(statement)
            db.execute("INSERT INTO account VALUES (1, 1000000, 899900, 0, 100, 2)")
            db.execute("INSERT INTO positions VALUES ('005930', 1, 100100)")
            db.execute("""INSERT INTO orders VALUES
                ('old','005930','buy',1,100000,0,100,'2026-12-16T10:30:00+09:00',NULL),
                ('open','000660','buy',1,200000,1,NULL,'2026-12-16T10:32:00+09:00',NULL)""")
            db.execute("""INSERT INTO fills VALUES
                (1,'old','instant',1,100000,100,1,899900,'2026-12-16T10:30:00+09:00')""")
            db.commit()

    def test_legacy_orders_cash_and_fills_survive_upgrade(self):
        with closing(Portfolio(self.path, clock=clock)) as p:
            state = p.snapshot()
            self.assertEqual(state["previous_close"], 999_900)
            self.assertEqual(state["daily"][0]["profit"], -100)
            self.assertEqual(state["daily_fees"], 0)
            self.assertEqual(state["receipts"][0]["settle_day"], "2026-12-18")
            self.assertEqual(state["available"], 699_900)
            self.assertEqual(state["version"], 2)
            self.assertEqual(state, p.trade(A, "buy", 1, 100_000, fee=100, request_id="old",
                                            expected_version=0, allowed=allowed))
        with closing(Portfolio(self.path, clock=clock)) as reopened:
            self.assertEqual(reopened.snapshot(), state)
            self.assertEqual(reopened.db.execute("PRAGMA user_version").fetchone()[0], 2)

    def test_failed_migration_keeps_original_schema_and_rows(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("UPDATE account SET cash=cash-1")
            db.commit()
        with self.assertRaises(sqlite3.DatabaseError):
            Portfolio(self.path, clock=clock)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM orders").fetchone()[0], 2)
            self.assertNotIn("day", [r[1] for r in db.execute("PRAGMA table_info(account)")])
