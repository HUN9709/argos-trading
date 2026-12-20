from contextlib import closing
from datetime import datetime
from pathlib import Path
import tempfile
import unittest

if __package__:
    from .execution import execute
    from .portfolio import Portfolio
else:
    from execution import execute
    from portfolio import Portfolio


A, B = "005930", "000660"
DAY = "2026-12-17"
AT = f"{DAY}T10:00:00+09:00"
NEXT = f"{DAY}T10:05:00+09:00"


def clock():
    return datetime.fromisoformat(AT)


def tick(symbol=A, price=90_100, second=1, **updates):
    moment = f"{DAY}T10:00:{second:02d}+09:00"
    item = dict(kind="tick", id=f"t-{symbol}-{second}", symbol=symbol, day=DAY, market="KRX",
                occurred=moment, collected=moment, available=moment,
                source="stream", seq=second, price=price, volume=100)
    return dict(item, **updates)


def target(symbol=A, weight=1000, intent="target", key="buy"):
    return dict(symbol=symbol, intent=intent, target_bps=weight, reason="모의 판단",
                decision_id=f"{key}-{symbol}")


class ExecutionTests(unittest.TestCase):
    def setUp(self):
        self.account = Portfolio(":memory:", clock=clock)
        self.addCleanup(self.account.close)
        self.prices = {A: 90_000, B: 200_000}

    def batch(self, decisions, ticks, **options):
        return execute(self.account, AT, decisions, self.prices, ticks, **options)

    def test_fills_chronological_outputs_in_decision_order(self):
        rows = self.batch([target(), target(B)], [tick(second=5), tick(B, 200_100)])
        self.assertEqual([row["symbol"] for row in rows], [A, B])
        self.assertEqual([row["qty"] for row in rows], [10, 5])
        self.assertEqual([row["fee"] for row in rows], [901, 1000])
        state = self.account.snapshot()
        self.assertEqual([r["symbol"] for r in state["receipts"]], [B, A])
        self.assertEqual(state["cash"], 8_096_599)
        self.assertEqual(self.account.clock, clock)
        self.assertEqual(state["receipts"][0]["timestamp"], f"{DAY}T10:00:01.000+09:00")
        self.assertEqual(rows[0]["order_id"], rows[0]["decision_id"])
        self.assertEqual(rows[0]["planned_qty"], 11)
        self.assertEqual(rows[0]["approved_qty"], 10)

    def test_first_observable_stream_only(self):
        invalid = [tick(occurred=AT), tick(source="backfill"), tick(available=NEXT),
                   tick(market="NXT"), tick(volume=0), tick(price=True), tick(seq=0),
                   tick(day="2026-12-16"), tick(collected=AT), tick(kind="bar")]
        later = tick(second=2, available=tick(second=9)["available"])
        best = tick(second=4, price=91_000)
        rows = self.batch([target()], [later, best, tick(second=6), best] + invalid)
        self.assertEqual(rows[0]["price"], 91_000)
        self.assertEqual(rows[0]["filled_at"], best["occurred"])
        self.assertEqual(self.account.snapshot()["count"], 1)

    def test_order_delay_excludes_earlier_trades_and_equal_instant(self):
        order_at = AT.replace("10:00:00", "10:00:04")
        after = AT.replace("10:00:00", "10:00:04.000001")
        delayed = tick(second=3, collected=after, available=after)
        at_order = tick(second=4)
        valid = tick(second=5, occurred=after, collected=after, available=after)
        [row] = self.batch([target()], [valid, delayed, at_order, tick(second=6)], order_at=order_at)
        self.assertEqual(row["qty"], 10)
        self.assertEqual((row["filled_at"], row["observed_at"]), (after, after))
        self.assertEqual(row["tick_id"], valid["id"])

    def test_order_delay_does_not_extend_interval(self):
        order_at = AT.replace("10:00:00", "10:00:04.001")
        [row] = self.batch([target()], [tick(second=4), tick(second=5, available=NEXT)], order_at=order_at)
        self.assertEqual(row["status"], "unfilled")
        self.assertEqual(self.account.snapshot()["count"], 0)

    def test_order_and_bar_time_shape_rejects_ambiguous_or_out_of_range(self):
        for when in (AT.replace("10:00:00", "09:59:59.9"), NEXT, AT.replace("+09", "+00"),
                     AT.replace("00+09", "00.0000001+09"), False):
            with self.subTest(when=when), self.assertRaises(ValueError):
                self.batch([target()], [tick()], order_at=when)
        with self.assertRaises(ValueError):
            execute(self.account, AT.replace("00+09", "00.000001+09"), [target()], self.prices, [tick()])
        self.assertEqual(self.account.snapshot()["count"], 0)

    def test_simultaneous_receipts_honor_ingest_order(self):
        arrived = tick(second=3)["available"]
        ticks = [tick(second=1, available=arrived, ingest_seq=12, price=89_000),
                 tick(second=2, available=arrived, ingest_seq=11, price=90_000)]
        [row] = self.batch([target()], ticks)
        self.assertEqual(row["price"], 90_000)

    def test_missing_fill_cannot_default_to_bar_close(self):
        [row] = self.batch([target()], [tick(occurred=AT), tick(available=NEXT)])
        self.assertEqual((row["status"], row["qty"], row["price"]), ("unfilled", 0, None))
        self.assertEqual(self.account.snapshot()["count"], 0)

    def test_falling_fill_price_never_increases_planned_qty(self):
        [row] = self.batch([target(B)], [tick(B, 100_000)])
        self.assertEqual((row["planned_qty"], row["approved_qty"], row["qty"]), (5, 5, 5))

    def test_partial_fill_volume_no_later_retries(self):
        [row] = self.batch([target()], [tick(volume=3), tick(second=2)])
        self.assertEqual((row["qty"], row["fee"]), (3, 270))
        self.assertFalse(self.account.snapshot()["open_orders"])
        self.assertEqual(self.account.snapshot()["positions"], {A: 3})

    def test_sell_costs_and_no_forced_sale_for_clipped_increase(self):
        self.batch([target()], [tick()])
        self.prices[A] = 120_000
        [keep] = self.batch([target(key="rise")], [tick(price=110_000)])
        self.assertEqual(keep["status"], "held")
        self.assertEqual(self.account.snapshot()["positions"], {A: 10})
        [sale] = self.batch([target(weight=0, key="exit")], [tick(price=88_000)])
        self.assertEqual((sale["side"], sale["qty"], sale["fee"], sale["tax"]),
                         ("sell", 10, 880, 1_760))
        self.assertEqual(self.account.snapshot()["cash"], 9_975_459)

    def test_keep_missing_and_explicit_zero_are_distinct_without_position(self):
        rows = [self.batch([target(A, weight, intent)], [tick()])[0] for weight, intent in
                [(None, "keep"), (None, "missing"), (0, "target")]]
        self.assertEqual([r["status"] for r in rows], ["held", "blocked", "held"])
        self.assertEqual([r["target_bps"] for r in rows], [None, None, 0])
        self.assertTrue(all(r["detail"] for r in rows))
        self.assertEqual(self.account.snapshot()["count"], 0)

    def test_risk_block_and_valuation_missing_each_stop_all_trades(self):
        self.batch([target()], [tick()])
        self.assertEqual(self.batch([target(B)], [tick(B)], blocked=True)[0]["status"], "blocked")
        del self.prices[A]
        self.assertEqual(self.batch([target(B)], [tick(B)])[0]["status"], "blocked")
        self.assertEqual(self.account.snapshot()["count"], 1)

    def test_insufficient_or_unknown_quote_for_unheld_is_local(self):
        del self.prices[A]
        rows = self.batch([target(), target(B)], [tick(), tick(B)])
        self.assertEqual([r["status"] for r in rows], ["blocked", "filled"])

    def test_unconfirmed_order_blocks_entire_account(self):
        self.account.reserve(A, "buy", 2, 90_000, request_id="open", expected_version=0,
                             allowed=lambda: True, unknown=True)
        rows = self.batch([target(), target(B)], [tick(), tick(B)])
        self.assertTrue(all(row["status"] == "blocked" for row in rows))
        self.assertEqual(self.account.snapshot()["reserved"], 180_000)

    def test_aggregate_allocation_never_uses_reserved_funds(self):
        c = "035420"
        self.prices[c] = 900_000
        self.account.reserve(c, "buy", 10, 900_000, request_id="open", expected_version=0,
                             allowed=lambda: True)
        rows = self.batch([target(), target(B)], [tick(), tick(B)])
        self.assertEqual([r["qty"] for r in rows], [10, 0])
        self.assertEqual(self.account.snapshot()["available"], 98_099)

    def test_repeat_and_duplicate_ids_never_double_fill(self):
        rows = self.batch([target(), target()], [tick()])
        self.assertTrue(all(row["status"] == "blocked" for row in rows))
        self.batch([target()], [tick()])
        rows = self.batch([target()], [tick()])
        self.assertEqual(rows[0]["status"], "blocked")
        self.assertEqual(self.account.snapshot()["count"], 1)

    def test_invalid_weight_cannot_become_zero(self):
        for bad in (None, False, 0.0, -1, 10_001):
            self.assertEqual(self.batch([target(weight=bad)], [tick()])[0]["status"], "blocked")
        self.assertEqual(self.account.snapshot()["count"], 0)

    def test_file_backed_account_always_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            with closing(Portfolio(Path(temp) / "untouched.db", clock=clock)) as ledger:
                with self.assertRaises(ValueError):
                    execute(ledger, AT, [target()], self.prices, [tick()])
                self.assertEqual(ledger.snapshot()["count"], 0)
