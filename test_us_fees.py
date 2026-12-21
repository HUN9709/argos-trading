"""Synthetic fee schedules, unrelated to any broker's published charges."""
from copy import deepcopy
from decimal import Decimal, ROUND_DOWN, localcontext
import json
import unittest

from us_fees import calculate


ZERO = dict(bps="0", minimum="0", per_share="0", extras="0")


class USFeeTests(unittest.TestCase):
    def test_mixed_fees_and_return_schema(self):
        # $1,000 principal, ten shares. Combine rate and per-share charges first.
        k = dict(bps="10", minimum="0.75", per_share="0.020", extras="0.05")
        a = dict(bps="1.5", minimum="0.50", per_share="0.01", extras="0.02")
        result = calculate("100.00", 10, k, a)
        self.assertEqual(json.loads(json.dumps(result)), dict(
            price="100.00", qty=10, kiwoom=k, alpaca=a, rows=[
                dict(provider="kiwoom", buy="1.20", sell="1.25", total="2.45",
                     breakeven_bps="24.5000"),
                dict(provider="alpaca", buy="0.50", sell="0.52", total="1.02",
                     breakeven_bps="10.2000")]))

    def test_minimum_applies_once_per_order_after_summing(self):
        terms = dict(bps="10", minimum="1", per_share="0.10", extras="0.20")
        row = calculate("100", 6, terms, ZERO)["rows"][0]
        self.assertEqual((row["buy"], row["sell"], row["total"]), ("1.20", "1.40", "2.60"))
        self.assertEqual(row["breakeven_bps"], "43.3333")

    def test_round_each_side_after_extras_before_total(self):
        below = dict(ZERO, minimum="0.004", extras="0.001")
        half = dict(ZERO, per_share="0.005")
        rows = calculate("3", 1, below, half)["rows"]
        self.assertEqual([(r["buy"], r["sell"], r["total"], r["breakeven_bps"]) for r in rows],
                         [("0.00", "0.01", "0.01", "33.3333"),
                          ("0.01", "0.01", "0.02", "66.6667")])

    def test_price_precision_and_sell_extras_once(self):
        sale = dict(ZERO, extras="0.01")
        row = calculate("0.0125", 8, ZERO, sale)["rows"][1]
        self.assertEqual((row["buy"], row["sell"], row["breakeven_bps"]),
                         ("0.00", "0.01", "1000.0000"))

    def test_zero_requires_explicit_input_and_copies_terms(self):
        terms = ZERO.copy()
        before = deepcopy(terms)
        result = calculate("10", 1, terms, terms)
        for row in result["rows"]:
            self.assertEqual((row["buy"], row["sell"], row["total"], row["breakeven_bps"]),
                             ("0.00", "0.00", "0.00", "0.0000"))
        result["kiwoom"]["bps"] = "10"
        self.assertEqual(terms, before)
        self.assertEqual(result["alpaca"], before)

    def test_missing_extra_or_incorrect_schedule_fields(self):
        for invalid in (None, [], {}, "0", dict(ZERO, other="0"),
                        *({k: v for k, v in ZERO.items() if k != key} for key in ZERO)):
            for pair in ((ZERO, invalid), (invalid, ZERO)):
                with self.subTest(pair=pair), self.assertRaises(ValueError):
                    calculate("100", 1, *pair)

    def test_no_silent_numeric_coercion_or_negative_fees(self):
        for invalid in (True, None, 1, 0.1, Decimal("1"), "", "1e-4", "1,000", "-0.1",
                        "+2", "７", "NaN", "Infinity", ".50", "5.", " 2", "0\n",
                        "1" * 15, "0." + "0" * 13):
            with self.subTest(price=invalid), self.assertRaises(ValueError):
                calculate(invalid, 1, ZERO, ZERO)
            for field in ZERO:
                with self.subTest(field=field, value=invalid), self.assertRaises(ValueError):
                    calculate("1", 1, ZERO, dict(ZERO, **{field: invalid}))

    def test_positive_price_and_whole_share_quantity(self):
        for qty in (0, -1, 1.5, 1.0, True, False, "2", None, 2**53):
            with self.subTest(qty=qty), self.assertRaises(ValueError):
                calculate("1", qty, ZERO, ZERO)
        with self.assertRaises(ValueError):
            calculate("0.0000", 1, ZERO, ZERO)

    def test_independent_decimal_context_and_large_integers(self):
        with localcontext() as context:
            context.prec = 4
            context.rounding = ROUND_DOWN
            result = calculate("99999999999999.999999999999", 2**53 - 1,
                               dict(ZERO, bps="1"), dict(ZERO, minimum="0.005"))
            self.assertEqual(result["rows"][0]["breakeven_bps"], "2.0000")
            self.assertEqual(result["rows"][1]["buy"], "0.01")
            self.assertEqual((context.prec, context.rounding), (4, ROUND_DOWN))


if __name__ == "__main__":
    unittest.main()
