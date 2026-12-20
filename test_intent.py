"""4.5.2 explicit trade directions against isolated paper accounts."""
from contextlib import closing
import unittest

if __package__:
    from .execution import execute
    from .portfolio import Portfolio
    from .test_execution import A, B, AT, clock, target, tick
else:
    from execution import execute
    from portfolio import Portfolio
    from test_execution import A, B, AT, clock, target, tick


PRICE = 100_000


def proposal(intent, bps=None, symbol=A, **overrides):
    row = dict(contract="intent.v2", intent=intent, target_bps=bps,
               symbol=symbol, decision_id="intent-" + symbol, reason="전략 의도")
    return dict(row, **overrides)


def ledger(held):
    account = Portfolio(":memory:", clock=clock)
    if held:
        account.trade(A, "buy", held, PRICE, request_id="seed", expected_version=0, allowed=lambda:True)
    return closing(account)


def batch(account, decision, ticks=None, **options):
    feed = [tick(price=PRICE)] if ticks is None else ticks
    row, = execute(account, AT, [decision], {A:PRICE}, feed, fee_bps=0, tax_bps=0, **options)
    return row


class ExplicitIntentTests(unittest.TestCase):
    def test_six_actions_at_ten_shares_are_distinct_before_fills(self):
        for action, bps, sale, status, code in (
                ("INCREASE_TO", 500, 0, "held", "at_target"),
                ("REDUCE_TO", 500, 5, "unfilled", "approved"),
                ("REBALANCE_TO", 500, 5, "unfilled", "approved"),
                ("EXIT", None, 10, "unfilled", "approved"),
                ("KEEP", None, 0, "held", "kept"),
                ("ABSTAIN", None, 0, "blocked", "abstained")):
            with self.subTest(action=action), ledger(10) as account:
                self.assertEqual(account.snapshot({A:PRICE})["equity"], 10_000_000)
                before = account.statement()
                row = batch(account, proposal(action, bps), [])
                self.assertEqual((row["planned_qty"], row["approved_qty"], row["qty"]), (sale, sale, 0))
                self.assertEqual(row["side"], "sell" if sale else None)
                self.assertEqual((row["status"], row["risk_reason"]), (status, code))
                self.assertEqual((row["contract"], row["intent"], row["original_intent"]),
                                 ("intent.v2", action, action))
                self.assertEqual(row["target_bps"], bps)
                self.assertTrue(row["detail"])
                self.assertEqual(before, account.statement())

    def test_direction_and_quantity_respect_current_position(self):
        for held, action, side, qty, after in (
                (10, "REDUCE_TO", "sell", 5, 5), (10, "REBALANCE_TO", "sell", 5, 5),
                (3, "REDUCE_TO", None, 0, 3), (0, "REDUCE_TO", None, 0, 0),
                (3, "INCREASE_TO", "buy", 2, 5), (3, "REBALANCE_TO", "buy", 2, 5),
                (5, "REBALANCE_TO", None, 0, 5), (10, "INCREASE_TO", None, 0, 10)):
            with self.subTest(held=held, action=action), ledger(held) as account:
                row = batch(account, proposal(action, 500))
                self.assertEqual((row["direction"], row["side"], row["qty"]), (side, side, qty))
                self.assertEqual(account.snapshot()["positions"].get(A, 0), after)
                if qty:
                    self.assertEqual(row["approved_bps"], 500)

    def test_risk_cap_never_turns_a_buy_into_a_sale(self):
        for action in ("INCREASE_TO", "REBALANCE_TO"):
            for cap, approved, code in ((0, 0, "cap"), (500, 0, "cap"), (900, 1, "reduced")):
                with self.subTest(action=action, cap=cap), ledger(8) as account:
                    row = batch(account, proposal(action, 1000), risk_cap_bps=cap)
                    self.assertEqual((row["planned_qty"], row["direction"]), (2, "buy"))
                    self.assertEqual((row["approved_qty"], row["qty"], row["risk_reason"]),
                                     (approved, approved, code))
                    self.assertEqual(account.snapshot()["positions"][A], 8 + approved)
        with ledger(10) as account:
            row = batch(account, proposal("REBALANCE_TO", 500), risk_cap_bps=0)
            self.assertEqual((row["side"], row["qty"]), ("sell", 5))

    def test_legacy_and_converted_targets_agree_without_changing_legacy_row_format(self):
        for bps, action, qty in ((500, "INCREASE_TO", 0), (0, "EXIT", 10)):
            with ledger(10) as original, ledger(10) as converted:
                old = batch(original, target(weight=bps))
                new = batch(converted, proposal(action, bps or None, original_intent="target"))
                self.assertEqual((old["qty"], new["qty"]), (qty, qty))
                self.assertEqual(new["original_intent"], "target")
                self.assertFalse(set(old) & {"contract", "risk_reason", "direction", "original_intent"})
                self.assertEqual(original.snapshot()["positions"], converted.snapshot()["positions"])

    def test_positive_sub_share_target_never_silently_liquidates(self):
        for action in ("REDUCE_TO", "REBALANCE_TO"):
            with ledger(10) as account:
                row = batch(account, proposal(action, 1))
                self.assertEqual((row["risk_reason"], row["qty"]), ("below_lot", 0))
                self.assertEqual(account.snapshot()["positions"][A], 10)

    def test_pending_buy_or_sell_prevents_fresh_rebalance_and_preserves_reservation(self):
        for side in ("buy", "sell"):
            with self.subTest(side=side), ledger(8) as account:
                account.reserve(A, side, 1, PRICE, request_id="pending", expected_version=1,
                                allowed=lambda:True)
                before = account.statement()
                row = batch(account, proposal("REBALANCE_TO", 500))
                self.assertEqual((row["direction"], row["planned_qty"]), ("sell", 3))
                self.assertEqual((row["risk_reason"], row["approved_qty"]), ("pending", 0))
                self.assertEqual(before, account.statement())

    def test_partial_reduction_charges_only_the_actual_fill(self):
        with ledger(10) as account:
            row, = execute(account, AT, [proposal("REDUCE_TO", 500)], {A:PRICE},
                           [tick(price=PRICE, volume=2), tick(price=PRICE, second=2)])
            self.assertEqual((row["approved_qty"], row["qty"], row["fee"], row["tax"]),
                             (5, 2, 200, 400))
            self.assertEqual(account.snapshot()["positions"][A], 8)
            self.assertFalse(account.snapshot()["open_orders"])

    def test_invalid_contract_cannot_override_limits_or_trigger_exit(self):
        cases = [dict(contract="intent.v3"), dict(original_intent="target"), dict(reason=""),
                 dict(approved_qty=10), dict(allowed=True), dict(side="sell"), dict(intent="target"),
                 dict(risk_cap_bps=1000), dict(intent="EXIT"), dict(intent="KEEP")]
        cases.extend(dict(target_bps=n) for n in (0, -1, 10_001, True, False, 1.0, "1", None))
        with ledger(10) as account:
            before = account.statement()
            for patch in cases:
                with self.subTest(patch=patch):
                    row = batch(account, dict(proposal("REDUCE_TO", 500), **patch))
                    self.assertEqual((row["status"], row["risk_reason"]), ("blocked", "invalid_intent"))
            for cap in (1001, -1, None, 0.0, True):
                with self.assertRaises(ValueError):
                    batch(account, proposal("EXIT"), risk_cap_bps=cap)
            self.assertEqual(before, account.statement())

    def test_gate_revocation_at_commit_rolls_back_and_blocks_rest_of_batch(self):
        permissions = iter([True, False, True])
        with ledger(0) as account:
            before = account.statement()
            rows = execute(account, AT, [proposal("INCREASE_TO", 500, s) for s in (A,B)],
                           {A:PRICE, B:PRICE}, [tick(price=PRICE), tick(B, PRICE, second=2)],
                           allowed=lambda:next(permissions))
            self.assertTrue(all(r["risk_reason"] == "account_blocked" and r["qty"] == 0 for r in rows))
            self.assertEqual(account.clock, clock)
            self.assertEqual(account.statement(), before)
            self.assertTrue(next(permissions))  # No reuse of a restored permit.

    def test_initial_permission_requires_strict_true(self):
        with ledger(10) as account:
            for denied in (None, False, 1):
                row = batch(account, proposal("EXIT"), allowed=lambda:denied)
                self.assertEqual((row["risk_reason"], row["qty"]), ("account_blocked", 0))
            self.assertEqual(account.snapshot()["positions"][A], 10)
