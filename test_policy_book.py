"""Disposable symbol-level books with no same-minute fills."""
from decimal import Decimal
import unittest

from policy_book import Book


class PolicyBookTests(unittest.TestCase):
    def test_costs_conservation_and_whole_share_cap(self):
        b = Book("KRW",10_000_000,20)
        b.mark(90000,100,False)
        b.plan(1000)
        self.assertEqual(b.summary()["held"],0)
        self.assertEqual(b.mark(90000,50,True),10)
        b.plan(0)
        self.assertEqual(b.mark(80000,20,True),-10)
        result = b.summary()
        self.assertEqual(result["fees"],1700)
        self.assertEqual(result["profit"],-101700)
        self.assertEqual(result["cash"],result["equity"])
        self.assertEqual(result["return_pct"],-1.017)

    def test_missing_minute_cancels_and_unfilled_quantity_never_retries(self):
        b = Book("KRW",10_000_000,0)
        b.mark(10000,10,False)
        b.plan(1000)
        self.assertEqual(b.mark(10000,10,False),0)
        b.plan(1000)
        self.assertEqual(b.mark(10000,2,True),2)
        self.assertEqual(b.mark(10000,10,True),0)
        self.assertEqual(b.snapshot("005930")["positions"],{"005930":2})

    def test_later_price_cannot_increase_sizing_or_break_budget(self):
        b = Book("KRW",1_000_000,20)
        b.mark(50000,10,False)
        b.plan(1000)
        self.assertEqual(b.mark(20000,10,True),2)
        b.plan(1000)
        self.assertEqual(b.mark(2_000_000,10,True),0)
        self.assertGreaterEqual(b.cash,0)

    def test_us_cost_rounding_and_no_currency_coercion(self):
        b = Book("USD",1000,5)
        b.mark(Decimal("10"),10,False)
        b.plan(1000)
        b.mark(Decimal("10"),10,True)
        self.assertEqual(b.summary()["fees"],"0.03")
        self.assertEqual(b.summary()["equity"],"999.97")
        with self.assertRaises(ValueError):
            b.snapshot("005930")
        for args in (("KRW",True,0),("EUR",100,0),("USD",100,-1)):
            with self.assertRaises(ValueError):
                Book(*args)

    def test_single_intent_per_minute(self):
        b = Book("KRW",1_000_000,0)
        b.mark(10000,20,False)
        b.plan(1000)
        with self.assertRaises(ValueError):
            b.plan(1000)
        with self.assertRaises(ValueError):
            b.plan(1001)
