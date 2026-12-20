import json
import unittest

if __package__:
    from .broker import BrokerUnavailable, MockBroker
else:
    from broker import BrokerUnavailable, MockBroker


A, B = "005930", "000660"


def restart(broker):
    return MockBroker(state=json.loads(json.dumps(broker.state, sort_keys=True)))


def account(broker, **kwargs):
    query_id = broker.query(delay=0, **kwargs)
    event, = broker.poll()
    assert event["query_id"] == query_id
    return event


class BrokerTests(unittest.TestCase):
    def test_injected_rejection_has_no_side_effects_on_balances(self):
        b = MockBroker()
        b.submit("r", A, "buy", 3, 90_000, outcome="rejected")
        event, = b.advance()
        self.assertEqual((event["kind"], event["reason"]), ("rejected", "mock_rejection"))
        snapshot = account(b)
        self.assertEqual(snapshot["events"], [event])
        self.assertEqual((snapshot["reserved"], snapshot["cash"]), (0, 10_000_000))
        self.assertFalse(snapshot["open_orders"])

    def test_delayed_command_cannot_be_declared_absent_before_resolution(self):
        b = MockBroker()
        self.assertIsNone(b.submit("a", A, "buy", 5, 90_000, delay=3))
        b.query()
        early, = b.advance(2)
        self.assertEqual((early["at"], early["cash"], early["reserved"]), (1, 10_000_000, 0))
        self.assertFalse(early["complete"])
        self.assertEqual(early["in_flight"], ["a"])
        self.assertEqual(early["processed"], [])
        accepted, = b.advance()
        self.assertEqual((accepted["kind"], accepted["at"]), ("accepted", 3))
        final = account(b)
        self.assertTrue(final["complete"])
        self.assertEqual(final["processed"], ["a"])
        self.assertEqual(final["available"], 9_550_000)
        self.assertEqual(final["quotes"], {A: 90_000, B: 200_000})
        self.assertEqual(final["at"], final["quote_at"])

    def test_fill_during_amend_and_cancel(self):
        b = MockBroker()
        b.submit("a", A, "buy", 5, 90_000, fee_bps=10, tax_bps=20)
        accepted, = b.advance()
        b.amend("a", "b", 89_000)
        b.schedule_fill("a", 2, 89_500)
        first, = b.advance()
        self.assertEqual(first["order_id"], accepted["order_id"])
        self.assertEqual((first["cumulative_qty"], first["fee"], first["tax"]), (2, 179, 0))
        self.assertEqual(account(b)["reserved"], 270_270)
        amended, = b.advance()
        self.assertEqual(amended["original_order_id"], first["order_id"])
        self.assertEqual((amended["request_id"], amended["command_id"]), ("a", "b"))
        self.assertEqual((amended["qty"], amended["remaining"]), (3, 3))
        after = account(b)
        self.assertEqual(after["reserved"], 267_267)
        self.assertEqual([o["request_id"] for o in after["open_orders"]], ["b"])
        b.cancel("b", "c")
        b.schedule_fill("b", 1)
        second, = b.advance()
        self.assertEqual(second["order_id"], amended["order_id"])
        self.assertNotEqual(first["fill_id"], second["fill_id"])
        self.assertEqual(account(b)["reserved"], 178_178)
        cancelled, = b.advance()
        self.assertEqual(cancelled["original_order_id"], second["order_id"])
        self.assertEqual((cancelled["cancelled_qty"], cancelled["remaining"]), (2, 0))
        final = account(b)
        self.assertEqual((final["positions"], final["fees"]), ({A: 3}, 268))
        self.assertEqual((final["cash"], final["available"]), (9_731_732, 9_731_732))
        self.assertEqual(final["open_orders"], [])
        self.assertEqual([e["seq"] for e in final["events"]], [1, 2, 3, 4, 5])

    def test_sellable_price_limits_and_per_fill_fees(self):
        b = MockBroker()
        b.submit("a", A, "buy", 3, 19_999, fee_bps=10)
        b.schedule_fill("a", 3, 20_000)
        b.schedule_fill("a", 2)
        b.schedule_fill("a", 1)
        accepted, one, two = b.advance()
        self.assertEqual((one["qty"], one["fee"], two["fee"]), (2, 39, 19))
        b.submit("s", A, "sell", 3, 21_000, fee_bps=10, tax_bps=20)
        b.submit("extra", A, "sell", 1, 21_000)
        b.schedule_fill("s", 1, 20_000)
        b.schedule_fill("s", 2, 21_100)
        opened, rejected, sold = b.advance()
        self.assertEqual((opened["kind"], rejected["reason"]), ("accepted", "insufficient_shares"))
        self.assertEqual((sold["fee"], sold["tax"]), (42, 84))
        self.assertEqual(account(b)["sellable"], {A: 0})
        b.cancel("s", "c")
        b.advance(2)
        final = account(b)
        self.assertEqual(final["positions"], final["sellable"])
        self.assertEqual(final["positions"], {A: 1})
        self.assertEqual((final["fees"], final["taxes"]), (100, 84))
        self.assertEqual(final["cash"], 10_000_000 - 59_997 + 42_200 - 184)

    def test_rejections_preserve_original_and_other_reservations(self):
        b = MockBroker(initial_cash=500)
        b.submit("a", A, "buy", 2, 100)
        b.submit("b", B, "buy", 2, 150)
        b.submit("c", A, "buy", 1, 1)
        a, other, rejected = b.advance()
        self.assertEqual(rejected["reason"], "insufficient_cash")
        b.amend("a", "a2", 101)
        rejected, = b.advance(2)
        self.assertEqual((rejected["kind"], rejected["reason"]), ("rejected", "insufficient_cash"))
        final = account(b)
        self.assertEqual([o["order_id"] for o in final["open_orders"]],
                         [a["order_id"], other["order_id"]])
        self.assertEqual(final["available"], 0)

    def test_fill_wins_over_pending_commands(self):
        for op in ("amend", "cancel"):
            with self.subTest(op=op):
                b = MockBroker()
                b.submit("a", A, "buy", 2, 90_000)
                b.advance()
                if op == "amend":
                    b.amend("a", "b", 89_000)
                else:
                    b.cancel("a", "b")
                b.schedule_fill("a", 2)
                filled, rejected = b.advance(2)
                self.assertEqual(filled["remaining"], 0)
                self.assertEqual((rejected["reason"], rejected["op"]), ("no_longer_open", op))
                final = account(b)
                self.assertEqual(final["positions"], {A: 2})
                self.assertEqual(final["open_orders"], [])

    def test_lost_ack_three_outcomes_require_a_complete_query(self):
        cases = (("lost_absent", [], 0), ("lost_open", ["accepted"], 360_000),
                 ("lost_partial", ["accepted", "fill"], 270_000))
        for outcome, kinds, reserved in cases:
            with self.subTest(outcome=outcome):
                b = MockBroker()
                b.submit("a", A, "buy", 4, 90_000, outcome=outcome)
                self.assertEqual(b.advance(), [])
                b = restart(b)
                with self.assertRaises(ValueError):
                    b.submit("a", A, "buy", 4, 90_000)
                b.set_fault("incomplete")
                partial = account(b)
                self.assertFalse(partial["complete"])
                self.assertEqual(partial["processed"], [])
                self.assertEqual(partial["absent"], [])
                self.assertFalse(b.health()["can_duplicate"])
                with self.assertRaises(ValueError):
                    b.duplicate()
                b.set_fault(None)
                final = account(b)
                self.assertTrue(final["complete"])
                self.assertEqual(final["processed"], ["a"])
                self.assertEqual(final["absent"], ["a"] if outcome == "lost_absent" else [])
                self.assertEqual([e["kind"] for e in final["events"]], kinds)
                self.assertEqual(final["reserved"], reserved)
                self.assertEqual(b.health()["sent"], 1)
                if outcome == "lost_partial":
                    self.assertEqual(final["positions"], {A: 1})
                    self.assertEqual(b.duplicate(), final["events"][-1])

    def test_same_second_order_and_query_watermark_survive_restart(self):
        b = MockBroker()
        b.submit("a", A, "buy", 2, 90_000)
        b.query()
        b.schedule_fill("a", 1)
        b.query()
        restored = restart(b)
        messages = b.advance(5)
        self.assertEqual(messages, restored.advance() + restored.advance(4))
        self.assertEqual(b.state, restored.state)
        accepted, before, fill, after = messages
        self.assertEqual(before["events"], [accepted])
        self.assertEqual(after["events"], [accepted, fill])
        self.assertEqual((before["seq"], after["seq"]), (1, 2))
        self.assertEqual((before["positions"], after["positions"]), ({}, {A: 1}))

    def test_duplicate_is_an_isolated_notification_even_after_close(self):
        b = MockBroker()
        b.submit("a", A, "buy", 1, 90_000)
        b.schedule_fill("a", 1, duplicate=True)
        accepted, actual, duplicate = b.advance()
        self.assertEqual(actual, duplicate)
        duplicate["qty"] = 7
        snapshot = account(b)
        self.assertEqual(snapshot["events"], [accepted, actual])
        snapshot["events"].clear()
        snapshot["positions"][A] = 99
        b = restart(b)
        self.assertEqual(b.duplicate(), actual)
        self.assertEqual(account(b)["positions"], {A: 1})
        self.assertEqual(b.health()["sent"], 1)

    def test_disconnect_or_auth_expiry_loses_delivery_but_not_execution(self):
        for fault in ("offline", "expired"):
            with self.subTest(fault=fault):
                b = MockBroker()
                b.submit("a", B, "buy", 2, 200_000)
                b.advance()
                b.set_fault(fault)
                with self.assertRaises(BrokerUnavailable):
                    b.query()
                b.schedule_fill("a", 1)
                self.assertEqual(b.advance(3), [])
                self.assertEqual(b.health()["last_ok"], 1)
                self.assertFalse(b.health()["can_duplicate"])
                b.set_fault(None)
                final = account(b)
                self.assertEqual(final["positions"], {B: 1})
                self.assertEqual(final["reserved"], 200_000)
                self.assertEqual(b.health()["last_ok"], 4)

    def test_faults_stop_sending_and_delayed_quote_is_stale(self):
        b = MockBroker()
        for fault in ("offline", "expired", "limited", "slow", "incomplete"):
            b.set_fault(fault)
            with self.assertRaises(BrokerUnavailable):
                b.submit("a", A, "buy", 1, 10)
        self.assertEqual(b.health()["sent"], 0)
        b.set_fault("limited")
        with self.assertRaises(BrokerUnavailable):
            b.query()
        b.set_fault("slow")
        b.query()
        self.assertEqual(b.advance(10), [])
        b.set_fault(None)
        late, = b.advance()
        self.assertEqual((late["quote_at"], late["at"]), (0, 11))
        self.assertEqual(b.health()["last_ok"], 0)
        self.assertEqual(account(b)["quote_at"], 11)

    def test_invalid_requests_leave_no_pending_work(self):
        b = MockBroker()
        for kwargs in (dict(delay=-1), dict(outcome="lost_partial"), dict(fee_bps=True),
                       dict(outcome="unknown"), dict(tax_bps=10_001)):
            with self.assertRaises(ValueError):
                b.submit("a", A, "buy", 1, 1, **kwargs)
        with self.assertRaises(ValueError):
            b.advance(False)
        with self.assertRaises(ValueError):
            b.set_fault("unknown")
        with self.assertRaises(ValueError):
            b.cancel("a", "b")
        self.assertEqual(b.state, MockBroker().state)


if __name__ == "__main__":
    unittest.main()
