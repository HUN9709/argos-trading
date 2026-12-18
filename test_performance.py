"""Performance accounting and the offline promotion checks."""
import math
import unittest

if __package__:
    from .performance import gate, metrics
else:
    from performance import gate, metrics


SEEDS = (7, 19, 43)


def curve(*amounts):
    return [dict(at=f"2026-12-10T10:{i*5:02d}:00+09:00", equity=value)
            for i, value in enumerate(amounts)]


def runs():
    # C and E tie A exactly, D ties B. H intentionally outperforms every pair.
    levels = {"A": (2, 5), "B": (-1, 3), "C": (2, 5), "D": (-1, 3),
              "E": (2, 5), "H": (9, 0)}
    return [dict(period=p, seed=s, strategy=k,
                 metrics=dict(return_pct=r, mdd_pct=d, p95_ms=50, attempts=1, failures=0, count=1))
            for p in ("validation", "test") for s in SEEDS for k, (r, d) in levels.items()]


def adjust(rows, strategy, period="test", seed=43, **changes):
    row = next(r for r in rows if r["strategy"] == strategy
               and r["period"] == period and r["seed"] == seed)
    row["metrics"].update(changes)


def failed(rows, gaps=0):
    report = gate(rows, SEEDS, gaps)
    return {c["name"] for c in report["criteria"] if not c["passed"]}


class MetricsTests(unittest.TestCase):
    def test_equity_already_includes_costs_and_open_positions(self):
        fills = [dict(status="filled", qty=2, price=25_000, fee=50, tax=0),
                 dict(status="filled", qty=1, price=55_000, fee=55, tax=110),
                 dict(status="held"), dict(status="blocked"), dict(status="unfilled")]
        result = metrics(curve(100_000, 110_000, 88_000, 105_600), fills, [1, 2], 0, ai_cost=25)
        self.assertEqual((result["profit"], result["return_pct"]), (5_600, 5.6))
        self.assertEqual((result["count"], result["fees"], result["taxes"]), (2, 105, 110))
        self.assertEqual((result["traded_value"], result["turnover_pct"]), (105_000, 105))
        self.assertEqual(result["ai_cost"], 25)
        self.assertEqual((result["intervals"], result["mdd_pct"]), (3, 20))
        # Returns are +10%, -20%, +20%. Sample variance is 13/300.
        self.assertAlmostEqual(result["sharpe"], 1 / math.sqrt(39))

    def test_gap_is_excluded_from_sharpe_but_not_drawdown_or_profit(self):
        series = curve(100_000, 110_000, 55_000, 49_500, 59_400)
        series[2]["continuous"] = False
        result = metrics(series, [], [], 0)
        self.assertEqual(result["intervals"], 3)
        self.assertAlmostEqual(result["sharpe"], 2 / math.sqrt(21))
        self.assertAlmostEqual(result["mdd_pct"], 55)
        self.assertEqual(result["profit"], -40_600)

    def test_insufficient_or_constant_returns_and_no_calls(self):
        for series in (curve(20, 19), curve(20, 20, 20), curve(100, 110, 121)):
            result = metrics(series, [], [], 0)
            self.assertIsNone(result["sharpe"])
            for key in ("count", "turnover_pct", "p95_ms", "failure_pct", "attempts", "ai_cost"):
                self.assertEqual(result[key], 0)

    def test_latency_uses_nearest_rank_including_failures(self):
        durations = list(range(20, 0, -1))
        result = metrics(curve(100, 100), [], durations, 3)
        self.assertEqual((result["attempts"], result["failures"], result["failure_pct"]), (20, 3, 15))
        self.assertEqual(result["p95_ms"], 19)
        self.assertEqual(durations[0], 20)
        self.assertEqual(metrics(curve(100, 100), [], [0.12], 1)["p95_ms"], 0.12)

    def test_rejects_invalid_capital_or_time_sequence(self):
        series = curve(100, 110)
        for case in ([], series[:1], series[::-1], [series[0]] * 2, curve(True, 100),
                     curve(10, 0), curve(-1, 10), curve(10, 5.0),
                     [series[0], dict(series[1], continuous=0)],
                     [series[0], dict(equity=120)]):
            with self.subTest(case=case), self.assertRaises(ValueError):
                metrics(case, [], [], 0)

    def test_rejects_invalid_cost_failure_count_or_duration(self):
        for invalid in (-1, math.inf, math.nan, True, "1"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                metrics(curve(10, 20), [], [invalid], 0)
        for failures, cost in ((-1, 0), (True, 0), (2, 0), (0, -1), (0, False), (0, 1.1)):
            with self.subTest(failures=failures, cost=cost), self.assertRaises(ValueError):
                metrics(curve(10, 20), [], [1], failures, ai_cost=cost)

    def test_rejects_invalid_fill_inputs(self):
        fill = dict(status="filled", price=1_000, qty=1, fee=1, tax=2)
        for change in (dict(price=0), dict(qty=0), dict(qty=True), dict(fee=-1),
                       dict(tax=-2), dict(tax=True), dict(price=1.5), dict(status="typo")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                metrics(curve(10, 20), [dict(fill, **change)], [], 0)


class GateTests(unittest.TestCase):
    def test_exact_thresholds_pass_but_paper_results_cannot_promote(self):
        rows = runs()
        self.assertEqual(len(rows), 36)
        report = gate(rows[::-1], SEEDS, 0)
        self.assertFalse(report["passed"])
        self.assertFalse(report["promoted"])
        self.assertEqual(report["decision"], "승격 보류 · 기존 규칙 유지")
        self.assertEqual(len(report["criteria"]), 7)
        self.assertEqual(report["reasons"], ["실자료 검증 · 실시세·모델 동시 검증 미완료"])

    def test_one_worse_return_fails_even_if_other_seeds_are_better(self):
        for key, target in (("C", 2), ("D", -1), ("E", 2)):
            for period in ("validation", "test"):
                rows = runs()
                adjust(rows, key, period, seed=7, return_pct=99)
                adjust(rows, key, period, seed=19, return_pct=target - 0.001)
                with self.subTest(strategy=key, period=period):
                    self.assertEqual(failed(rows), {"비용 차감 수익률", "실자료 검증"})

    def test_drawdown_has_both_absolute_and_relative_limits(self):
        rows = runs()
        adjust(rows, "D", mdd_pct=3.001)
        self.assertEqual(failed(rows), {"최대 낙폭", "실자료 검증"})
        rows = runs()
        adjust(rows, "A", mdd_pct=6)
        adjust(rows, "C", mdd_pct=5.001)
        self.assertEqual(failed(rows), {"최대 낙폭", "실자료 검증"})

    def test_lag_failure_missing_calls_data_gaps_and_no_fill_block(self):
        self.assertEqual(failed(runs(), 1), {"데이터 연속성", "실자료 검증"})
        for patch, expected in ((dict(p95_ms=50.0001), {"추론 지연"}),
                                (dict(failures=1), {"추론 실패"}),
                                (dict(attempts=0, p95_ms=0), {"추론 지연", "추론 실패"}),
                                (dict(count=0), {"최소 체결"})):
            rows = runs()
            adjust(rows, "E", **patch)
            with self.subTest(patch=patch):
                self.assertEqual(failed(rows), expected | {"실자료 검증"})

    def test_rejects_incomplete_duplicate_or_foreign_runs(self):
        rows = runs()
        for invalid in ([], rows[:-1], rows + rows[-1:], rows[:-1] + rows[:1],
                        rows[:-1] + [dict(rows[-1], period="train")],
                        rows[:-1] + [dict(rows[-1], strategy="X")]):
            with self.assertRaises(ValueError):
                gate(invalid, SEEDS, 0)
        for seeds, gaps in (((), 0), (SEEDS + (7,), 0), (SEEDS, False), (SEEDS, -1)):
            with self.assertRaises(ValueError):
                gate(rows, seeds, gaps)

    def test_rejects_nonfinite_or_inconsistent_run_summaries(self):
        for patch in (dict(return_pct=math.nan), dict(mdd_pct=math.inf), dict(p95_ms=math.nan),
                      dict(mdd_pct=-1), dict(p95_ms=-1), dict(count=True),
                      dict(failures=-1), dict(failures=2), dict(attempts=1.5)):
            rows = runs()
            adjust(rows, "E", **patch)
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                gate(rows, SEEDS, 0)


if __name__ == "__main__":
    unittest.main()
