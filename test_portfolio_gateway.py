"""Confirmed broker events against an isolated paper account."""
from datetime import datetime, timezone
import unittest

if __package__:
    from .portfolio import Portfolio
else:
    from portfolio import Portfolio


A, B = "005930", "000660"


class GatewayLedgerTests(unittest.TestCase):
    def setUp(self):
        self.clock = lambda: datetime(2026, 12, 17, tzinfo=timezone.utc)
        self.p = Portfolio(":memory:", 1_000_000, clock=self.clock)
        self.addCleanup(lambda: self.p.close())

    def restart(self):
        image = self.p.db.serialize()
        self.p.close()
        self.p = Portfolio(":memory:", clock=self.clock)
        self.p.db.deserialize(image)

    def reserve(self, key="buy", *, symbol=A, side="buy", qty=5, price=100_000,
                unknown=False, owner="strategy"):
        return self.p.reserve(symbol, side, qty, price, request_id=key, unknown=unknown,
                              expected_version=self.p.snapshot()["version"], owner=owner,
                              allowed=lambda: True, fee_bps=10, tax_bps=20)

    def test_pre_gateway_statement_bytes(self):
        # Fixed digests from the pre-gateway v2 ledger, including replay normalization.
        self.reserve(unknown=True)
        self.assertEqual(self.p.statement()["digest"],
                         "8d7e0b464d421cd95a64f9ec8cb68cfc3d37280b6ac1ff59793e35c07f8e4f1b")
        self.assertEqual(self.p.statement(normalize_unknown=True)["digest"],
                         "e75b883f7347b155faa86e5bece6a96e1e224c1e81a2d2a234eeb75fae7c3b8b")
        self.p.confirm("buy", verified=True)
        self.p.fill("buy", 2, 99_000, fill_id="f")
        self.p.cancel("buy")
        self.assertEqual(self.p.statement()["digest"],
                         "d2d7e47bcb9710a78434af72c20fa4884b4ab4eb1ec466df49ec804483938d67")

    def test_negative_lookup_releases_only_unknown_hold_and_burns_id(self):
        self.reserve("other", symbol=B, qty=2)
        before = self.reserve(unknown=True)
        self.assertEqual(before["reserved"], 700_700)
        for args in ({}, {"verified": 1}, {"verified": True, "expected_version": 1}):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.p.reject_unknown("buy", **args)
        self.assertEqual(before, self.p.snapshot())
        after = self.p.reject_unknown("buy", verified=True, expected_version=2)
        self.assertEqual((after["available"], after["reserved"], after["count"]),
                         (799_800, 200_200, 0))
        self.restart()
        self.assertEqual(self.p.reject_unknown("buy", verified=True, expected_version=2), after)
        self.assertEqual(self.reserve(unknown=True), after)
        for operation in (lambda: self.p.confirm("buy", verified=True),
                          lambda: self.p.fill("buy", 1, 90_000, fill_id="late"),
                          lambda: self.p.reject_unknown("other", verified=True)):
            with self.assertRaises(ValueError):
                operation()
        self.assertEqual(self.p.snapshot(), after)
        self.reserve("fresh", qty=1)

    def test_sell_hold_release_cannot_reverse_a_positive_lookup(self):
        self.reserve()
        self.p.fill("buy", 5, 100_000, fill_id="1")
        self.assertEqual(self.reserve("s", side="sell", unknown=True)["sellable"][A], 0)
        self.assertEqual(self.p.reject_unknown("s", verified=True)["sellable"][A], 5)
        self.reserve("accepted", side="sell", unknown=True)
        self.p.confirm("accepted", verified=True)
        after = self.p.fill("accepted", 1, 110_000, fill_id="accepted-fill")
        with self.assertRaises(ValueError):
            self.p.reject_unknown("accepted", verified=True)
        self.assertEqual(self.p.snapshot(), after)

    def test_partial_late_fill_then_replacement_uses_actual_remaining(self):
        self.reserve()
        self.p.fill("buy", 2, 99_000, fill_id="one")
        self.p.request_cancel("buy")
        self.p.fill("buy", 1, 98_000, fill_id="late")
        args = dict(replacement_id="child", price=110_000, qty=3, verified=True, expected_version=4)
        received = []
        self.p.before_commit = received.append
        state = self.p.replace("buy", **args)
        self.assertEqual(received, [state])
        self.assertEqual((state["version"], state["reserved"], state["available"]),
                         (5, 220_220, 483_484))
        self.assertEqual([tuple(row) for row in self.p.db.execute(
            "SELECT request_id, status, remaining FROM paper_orders ORDER BY request_id")],
            [("buy", "CANCELLED", 2), ("child", "OPEN", 2)])
        self.restart()
        self.assertEqual(self.p.replace("buy", **args), state)
        self.assertEqual(self.p.fill("buy", 1, 98_000, fill_id="late"), state)
        with self.assertRaises(ValueError):
            self.p.fill("buy", 1, 98_000, fill_id="new")
        with self.assertRaises(ValueError):
            self.p.fill("child", 2, 110_001, fill_id="over")
        final = self.p.fill("child", 2, 109_000, fill_id="final")
        self.assertEqual((final["cash"], final["cost_basis"][A], final["reserved"]),
                         (485_486, 514_514, 0))
        self.assertEqual(self.p.replace("buy", **args), final)

    def test_sell_reduction_inherits_fees_taxes_and_cost_basis(self):
        self.reserve()
        self.p.fill("buy", 5, 100_000, fill_id="1")
        self.reserve("sell", side="sell", qty=4)
        self.p.fill("sell", 1, 110_000, fill_id="1")
        state = self.p.replace("sell", replacement_id="new", price=120_000, qty=2, verified=True)
        self.assertEqual(state["sellable"][A], 2)
        with self.assertRaises(ValueError):
            self.p.fill("new", 2, 119_999, fill_id="under")
        final = self.p.fill("new", 2, 121_000, fill_id="2")
        self.assertEqual((final["cash"], final["fees"], final["taxes"], final["realized"]),
                         (850_444, 852, 704, 50_644))
        self.assertEqual(final["sellable"][A], 2)

    def test_replacement_id_conflicts_and_linked_replays(self):
        self.reserve()
        self.p.replace("buy", replacement_id="n1", price=90_000, verified=True)
        state = self.p.replace("n1", replacement_id="n2", price=95_000, verified=True)
        before = self.p.statement()
        self.restart()
        self.assertEqual(self.p.replace("buy", replacement_id="n1", price=90_000, verified=True),
                         state)
        for args in (dict(replacement_id="n1", price=90_001),
                     dict(replacement_id="n1", price=90_000, qty=5),
                     dict(replacement_id="n2", price=95_000),
                     dict(replacement_id="n3", price=95_000)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.p.replace("buy", **args, verified=True)
        with self.assertRaises(ValueError):
            self.reserve("n2", price=95_000)
        self.assertEqual(self.p.statement(), before)
        self.p.db.execute("DELETE FROM paper_replacements WHERE request_id='buy'")
        self.assertNotEqual(before["digest"], self.p.statement()["digest"])

    def test_failed_reprice_or_stale_version_preserves_old_order_and_other_holds(self):
        self.reserve("other", symbol=B, qty=4)
        self.p.move_cash(10, request_id="deposit", expected_version=1)
        before = self.reserve()
        args = dict(replacement_id="new", price=100_000, verified=True)
        for invalid in (dict(price=120_000), dict(expected_version=2), dict(cap=4),
                        dict(price=True), dict(qty=0), dict(qty=6), dict(verified=1),
                        dict(replacement_id="buy"), dict(replacement_id="other"),
                        dict(replacement_id="deposit")):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.p.replace("buy", **(args | invalid))
        self.assertEqual(self.p.snapshot(), before)
        self.assertEqual(self.p.replace("buy", **args)["reserved"], before["reserved"])

    def test_no_replacement_for_unconfirmed_external_or_completed_orders(self):
        self.reserve("external", symbol=B, qty=1, owner="external")
        self.reserve(unknown=True)
        for key in ("buy", "external"):
            with self.assertRaises(ValueError):
                self.p.replace(key, replacement_id="new", price=90_000, verified=True)
        self.p.confirm("buy", verified=True)
        self.p.request_cancel("buy")
        final = self.p.fill("buy", 5, 100_000, fill_id="last")
        with self.assertRaises(ValueError):
            self.p.replace("buy", replacement_id="new", price=90_000, verified=True)
        self.assertEqual(self.p.snapshot(), final)

    def test_gateway_failure_rolls_back_event_and_all_ledger_steps(self):
        before = self.p.snapshot()
        self.p.db.execute("CREATE TABLE events(id TEXT PRIMARY KEY)")
        with self.assertRaises(RuntimeError), self.p.transaction() as db:
            db.execute("INSERT INTO events VALUES ('ack')")
            self.reserve(unknown=True)
            self.p.confirm("buy", verified=True)
            self.p.fill("buy", 2, 95_000, fill_id="fill")
            self.p.replace("buy", replacement_id="n", price=85_000, verified=True)
            self.assertEqual(self.p.statement()["orders"], 2)
            raise RuntimeError("gateway down")
        self.assertEqual(self.p.snapshot(), before)
        self.assertFalse(self.p.db.execute("SELECT * FROM events").fetchall())

    def test_savepoint_contains_failed_amendment_and_keeps_late_fill(self):
        self.reserve()
        with self.p.transaction():
            after = self.p.fill("buy", 2, 95_000, fill_id="fill")
            with self.assertRaises(ValueError):
                self.p.replace("buy", replacement_id="n", price=400_000, verified=True)
            self.assertTrue(self.p.db.in_transaction)
        self.restart()
        self.assertEqual(self.p.snapshot(), after)
