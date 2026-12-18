"""Paper experiment metrics, evaluated at boundaries of five-minute bars."""
import math
from statistics import mean, stdev


def _integer(value, minimum=0):
    return type(value) is int and value >= minimum


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def metrics(curve, fills, latencies, failures, *, ai_cost=0):
    if (len(curve) < 2
            or any(not isinstance(p, dict) or not _integer(p.get("equity"), 1)
                   or type(p.get("continuous", True)) is not bool
                   or type(p.get("at")) not in (int, str) or p["at"] == ""
                   or type(p["at"]) is not type(curve[0]["at"]) for p in curve)
            or any(a["at"] >= b["at"] for a, b in zip(curve, curve[1:]))):
        raise ValueError("시간순 평가 자산을 확인하세요.")
    if (not _integer(failures) or failures > len(latencies)
            or any(not _finite(t) or t < 0 for t in latencies)
            or not _integer(ai_cost)):
        raise ValueError("추론 횟수, 지연 또는 비용을 확인하세요.")
    trades = []
    for row in fills:
        if not isinstance(row, dict) or row.get("status") not in ("filled", "held", "blocked", "unfilled"):
            raise ValueError("체결 상태를 확인하세요.")
        if row["status"] == "filled":
            if (not _integer(row.get("price"), 1) or not _integer(row.get("qty"), 1)
                    or not _integer(row.get("fee")) or not _integer(row.get("tax"))):
                raise ValueError("체결가·수량과 거래비용을 확인하세요.")
            trades.append(row)
    capital = peak = curve[0]["equity"]
    returns, drawdown = [], 0
    for previous, point in zip(curve, curve[1:]):
        value = point["equity"]
        peak = max(peak, value)
        drawdown = max(drawdown, (peak-value)/peak)
        if point.get("continuous", True):
            returns.append((value-previous["equity"])/previous["equity"])
    deviation = stdev(returns) if len(returns) >= 2 else 0
    profit = curve[-1]["equity"] - capital
    volume = sum(r["price"] * r["qty"] for r in trades)
    attempts = len(latencies)
    return dict(return_pct=100*profit/capital, profit=profit, mdd_pct=100*drawdown,
                sharpe=mean(returns)/deviation if deviation else None, intervals=len(returns),
                turnover_pct=100*volume/capital, traded_value=volume,
                attempts=attempts, failures=failures, failure_pct=100*failures/attempts if attempts else 0,
                p95_ms=sorted(latencies)[math.ceil(.95*attempts)-1] if attempts else 0,
                ai_cost=ai_cost, count=len(trades), fees=sum(r["fee"] for r in trades),
                taxes=sum(r["tax"] for r in trades))


def gate(runs, seeds, gaps):
    """Pre-registered worst-case checks. There is no route to the order engine."""
    benchmarks = {"C":"A", "D":"B", "E":"A"}
    seeds = tuple(seeds)
    if (not _integer(gaps) or not all(_integer(s) for s in seeds) or len(set(seeds)) != len(seeds)):
        raise ValueError("시드 목록과 결손 횟수를 확인하세요.")
    lookup = {}
    for run in runs:
        if (not isinstance(run, dict) or not _integer(run.get("seed"))
                or run.get("period") not in ("validation", "test")
                or run.get("strategy") not in tuple("ABCDEH")):
            raise ValueError("전략·시드·평가 기간을 확인하세요.")
        m = run.get("metrics")
        if (not isinstance(m, dict)
                or not _finite(m.get("return_pct")) or not _finite(m.get("mdd_pct"))
                or not 0 <= m["mdd_pct"] <= 100 or not _finite(m.get("p95_ms")) or m["p95_ms"] < 0
                or not all(_integer(m.get(k)) for k in ("attempts", "failures", "count"))
                or m["failures"] > m["attempts"]):
            raise ValueError("수익률·낙폭·추론·체결 지표를 확인하세요.")
        lookup[run["period"], run["seed"], run["strategy"]] = m
    required = {(period, seed, key) for period in ("validation","test")
                for seed in seeds for key in "ABCDEH"}
    if set(lookup) != required or len(lookup) != len(runs) or not required:
        raise ValueError("전략·시드·평가 기간 조합이 누락되거나 중복됐습니다.")
    pairs = [(m, lookup[p,s,benchmarks[k]]) for (p,s,k),m in lookup.items() if k in benchmarks]
    delta = min(m["return_pct"]-ref["return_pct"] for m,ref in pairs)
    mdd = max(m["mdd_pct"] for m,_ in pairs)
    excess = max(m["mdd_pct"]-ref["mdd_pct"] for m,ref in pairs)
    latency = max(m["p95_ms"] for m,_ in pairs)
    failures = sum(m["failures"] for m,_ in pairs)
    tried = min(m["attempts"] for m,_ in pairs)
    count = min(m["count"] for m,_ in pairs)
    checks = [
        ("비용 차감 수익률", "기준 전략 이상", f"최저 차이 {delta:+.4f}%p", delta >= 0),
        ("최대 낙폭", "기준 이하 및 5% 이내", f"{mdd:.3f}% · 최대 차이 {excess:+.3f}%p",
         mdd <= 5 and excess <= 0),
        ("추론 지연", "95백분위 50ms 이하", f"최대 {latency:.3f}ms", latency <= 50 and tried > 0),
        ("추론 실패", "전체 0건", f"{failures}건", failures == 0 and tried > 0),
        ("데이터 연속성", "미준비 관찰 0건", f"{gaps}건", gaps == 0),
        ("최소 체결", "조합당 1건 이상", f"최소 {count}건", count >= 1),
        ("실자료 검증", "실제 시세와 모델 검증", "실시세·모델 동시 검증 미완료", False),
    ]
    criteria = [dict(name=n,limit=l,actual=a,passed=p) for n,l,a,p in checks]
    reasons = [f"{n} · {a}" for n,_,a,p in checks if not p]
    return dict(criteria=criteria, reasons=reasons, passed=not reasons, promoted=False,
                decision="승격 보류 · 기존 규칙 유지")
