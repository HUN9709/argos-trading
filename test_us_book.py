"""Unit checks for the read-only US paper book. No credentials, files or network."""
from copy import deepcopy
from decimal import Decimal
import unittest

import us_book as book


AT = "2026-12-21T15:00:00+00:00"
KIWOOM = dict(account="0000123456", currency="USD", cash="100.00", available="95.12",
              equity=None, positions=[])
ALPACA = dict(account="PAPER-demo-b9x1", currency="USD", cash="40", available=None,
              equity="50.00", positions=[])
APPLE = dict(symbol="AAPL", qty="2", price="10.25", avg="9.75")


class USSnapshotTests(unittest.TestCase):
    def test_kiwoom_card_and_payload_projection(self):
        for account in ("00001234", "0000123456"):
            with self.subTest(length=len(account)):
                raw = dict(KIWOOM, account=account, internal="private",
                           positions=[dict(APPLE, note="private")])
                before = deepcopy(raw)
                snapshot = book.snapshot("kiwoom", raw, "1234", AT)
                self.assertEqual(raw, before)
                self.assertNotIn(account, repr(snapshot))
                self.assertNotIn("private", repr(snapshot))
                self.assertEqual(snapshot, dict(
                    suffix="1234", at=AT, cash="100.00", available="95.12",
                    estimated=True, equity="120.50",
                    positions=[dict(APPLE, value="20.50", unrealized="1.00")]))

    def test_alpaca_reported_equity_and_missing_available(self):
        snapshot = book.snapshot("alpaca", dict(ALPACA, positions=[APPLE]), "B9X1", AT)
        self.assertEqual(snapshot["suffix"], "B9X1")
        self.assertEqual(snapshot["equity"], "50.00")
        self.assertFalse(snapshot["estimated"])
        self.assertIsNone(snapshot["available"])
        self.assertNotIn(ALPACA["account"], repr(snapshot))

    def test_reject_wrong_account_wrong_provider_and_currency(self):
        for provider, raw, suffix in (
                ("kiwoom", KIWOOM, "3456"), ("kiwoom", KIWOOM, 1234),
                ("kiwoom", KIWOOM, "123"), ("kiwoom", KIWOOM, "１２３４"),
                ("kiwoom", dict(KIWOOM, account="000012345"), "1234"),
                ("kiwoom", dict(KIWOOM, account="A0001234"), "1234"),
                ("alpaca", ALPACA, "BCDE"), ("alpaca", ALPACA, "b9x1"),
                ("alpaca", dict(ALPACA, account="bad/B9X1"), "B9X1"),
                ("other", KIWOOM, "1234"), ("kiwoom", dict(KIWOOM, currency="KRW"), "1234"),
                ("alpaca", dict(ALPACA, currency="EUR"), "B9X1")):
            with self.subTest(provider=provider, suffix=suffix):
                with self.assertRaises(ValueError) as rejected:
                    book.snapshot(provider, raw, suffix, AT)
                self.assertNotIn(raw["account"], str(rejected.exception))

    def test_reject_invalid_and_unbounded_decimal_inputs(self):
        for invalid in (True, 10, 1.2, Decimal("1"), "NaN", "Infinity", "2e2", "+42",
                        "1,000", " 10", ".45", "5.", "1\n", "１２", "9" * 15, "0." + "1" * 13):
            for field in ("available", "cash", "equity"):
                with self.subTest(field=field, value=invalid), self.assertRaises(ValueError):
                    book.snapshot("kiwoom", dict(KIWOOM, **{field: invalid}), "1234", AT)
        with self.assertRaises(ValueError):
            book.snapshot("kiwoom", dict(KIWOOM, available="-1"), "1234", AT)

    def test_reject_bad_or_duplicate_positions(self):
        for positions in (
                (), [APPLE, APPLE], [dict(APPLE, symbol="005930")], [dict(APPLE, symbol="aapl")],
                [dict(APPLE, symbol="AAPL/US")], [dict(APPLE, qty="0")], [dict(APPLE, qty="1e3")],
                [dict(APPLE, avg="-1")], [dict(APPLE, price="0")], [dict(APPLE, price="-3")],
                [dict(APPLE, qty=1)], [dict(APPLE, avg=2.3)], [dict(APPLE, price=None)]):
            with self.subTest(positions=positions), self.assertRaises(ValueError):
                book.snapshot("kiwoom", dict(KIWOOM, positions=positions), "1234", AT)

    def test_fractional_short_and_signed_half_cent_profit(self):
        rows = [dict(symbol="BRK.B", qty="-0.5", price="10.01", avg="10"),
                dict(symbol="AAPL", qty="0.5", price="10.01", avg="10")]
        snapshot = book.snapshot("alpaca", dict(ALPACA, cash="-0.005", equity=None,
                                                positions=rows), "B9X1", AT)
        self.assertEqual(snapshot["equity"], "-0.01")
        self.assertEqual([(p["symbol"], p["value"], p["unrealized"])
                          for p in snapshot["positions"]],
                         [("AAPL", "5.01", "0.01"), ("BRK.B", "-5.01", "-0.01")])

    def test_round_only_after_adding_unrounded_positions(self):
        rows = [dict(APPLE, symbol=s, qty="0.5", price="10.01") for s in ("A", "B")]
        snapshot = book.snapshot("kiwoom", dict(KIWOOM, positions=rows), "1234", AT)
        self.assertEqual([p["value"] for p in snapshot["positions"]], ["5.01", "5.01"])
        self.assertEqual(snapshot["equity"], "110.01")
        reported = book.snapshot("alpaca", dict(ALPACA, equity="123.455"), "B9X1", AT)
        self.assertEqual(reported["equity"], "123.46")


class USReferenceTotalsTests(unittest.TestCase):
    def setUp(self):
        self.accounts = dict(kiwoom=book.snapshot("kiwoom", KIWOOM, "1234", AT),
                             alpaca=book.snapshot("alpaca", ALPACA, "B9X1", AT))

    def test_fx_bounds_and_type(self):
        for rate, bps in (("0", 0), ("-1", 10), ("1e3", 0), ("1000000", 1),
                          ("1300.12345", 0), ("1,200", 0), (None, 1), (1300, 2),
                          ("1400", True), ("1400", -1), ("1400", 1.0), ("1", 1001)):
            with self.subTest(rate=rate, fee=bps), self.assertRaises(ValueError):
                book.convert(rate, bps, AT)
        for rate, bps in (("0.0001", 0), ("999999.9999", 1000)):
            self.assertEqual(book.convert(rate, bps, AT), dict(rate=rate, fee_bps=bps, at=AT))

    def test_no_exchange_rate_or_no_us_accounts(self):
        self.assertIsNone(book.totals({"kiwoom": None, "alpaca": None}, {"rate": None}, 100))
        self.accounts["alpaca"] = None
        result = book.totals(self.accounts, {"rate": None}, domestic=500_000)
        self.assertEqual(result, dict(usd="100.00", providers=1, local_krw="500000",
                                      krw=None, fee=None, net=None, combined_krw=None))

    def test_two_accounts_and_gross_combined_without_ledger_mutation(self):
        fx = book.convert("1300", 10, AT)
        before = deepcopy(self.accounts)
        result = book.totals(self.accounts, fx, domestic=500_000)
        self.assertEqual(result, dict(usd="150.00", providers=2, krw="195000", fee="195",
                                      net="194805", local_krw="500000", combined_krw="695000"))
        self.assertEqual(self.accounts, before)
        self.assertEqual(book.totals(self.accounts, fx, domestic=500_000), result)
        self.assertIsNone(book.totals(self.accounts, fx)["combined_krw"])

    def test_whole_won_rounding_and_negative_exposure(self):
        for usd, gross, net in (("1.00", "101", "100"), ("-1.00", "-101", "-102")):
            result = book.totals({"alpaca": {"equity": usd}}, book.convert("100.5", 50, AT))
            self.assertEqual((result["krw"], result["fee"], result["net"]), (gross, "1", net))
        # 99.5 gross rounds to 100. Its 0.4975 fee still rounds down to 0.
        result = book.totals({"kiwoom": {"equity": "1"}}, book.convert("99.5", 50, AT))
        self.assertEqual((result["krw"], result["fee"], result["net"]), ("100", "0", "100"))

    def test_reject_invalid_domestic_or_exchange_inputs_at_sum(self):
        fx = book.convert("1300", 10, AT)
        for domestic in (True, "120", 23.5):
            with self.assertRaises(ValueError):
                book.totals(self.accounts, fx, domestic)
        with self.assertRaises(ValueError):
            book.totals(self.accounts, dict(fx, fee_bps=-5))
        with self.assertRaises(ValueError):
            book.totals(dict(self.accounts, alpaca={"equity": "NaN"}), fx)


if __name__ == "__main__":
    unittest.main()
