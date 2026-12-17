"""One offline five-minute decision batch against an isolated paper account."""
from datetime import datetime, timedelta
import re

if __package__:
    from .portfolio import KST, MAX_INTEGER, Portfolio
else:
    from portfolio import KST, MAX_INTEGER, Portfolio


SHARE_CAP = 10
WEIGHT_CAP_BPS = 1_000


def _instant(value):
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo != KST or parsed.isoformat(timespec="seconds") != value:
        raise ValueError("초 단위 한국 시각을 사용하세요.")
    return parsed


def _positive(value):
    return type(value) is int and 0 < value <= MAX_INTEGER


def _first_ticks(ticks, start):
    """Use the first observable executable trade, never a historical backfill."""
    end = start + timedelta(minutes=5)
    day = start.date().isoformat()
    first = {}
    for tick in ticks:
        if (not isinstance(tick, dict) or tick.get("kind") != "tick"
                or tick.get("source") != "stream" or tick.get("day") != day
                or tick.get("market") != "KRX" or not isinstance(tick.get("symbol"), str)
                or not isinstance(tick.get("id"), str) or not tick["id"]
                or not _positive(tick.get("price")) or not _positive(tick.get("volume"))
                or not _positive(tick.get("seq"))):
            continue
        try:
            occurred, collected, available = (
                _instant(tick[field]) for field in ("occurred", "collected", "available"))
        except (KeyError, ValueError, TypeError):
            continue
        if not start < occurred <= collected <= available < end or available.date() != start.date():
            continue
        key = (available, occurred, tick["seq"], tick["id"])
        symbol = tick["symbol"]
        if symbol not in first or key < first[symbol][0]:
            first[symbol] = key, tick
    return first


def _affordable(cash, price, fee_bps, qty):
    # At most SHARE_CAP attempts. Use the same per-fill integer rounding as Portfolio.
    while qty and qty * price + qty * price * fee_bps // 10_000 > cash:
        qty -= 1
    return qty


def _result(decision):
    return dict(decision, status="blocked", side=None, qty=0, price=None, filled_at=None,
                observed_at=None, tick_id=None, fee=0, tax=0, detail="", order_id=None,
                planned_qty=0, approved_qty=0, approved_bps=None)


def _plan(row, state, price, equity, cash, fee_bps):
    """Allocate the known buying power before examining any future prices."""
    symbol = row["symbol"]
    intent, weight = row.get("intent"), row.get("target_bps")
    if intent == "keep" and weight is None:
        row.update(status="held", detail=row.get("reason") or "유지 · 주문 변경 없음")
    elif intent == "missing":
        row["detail"] = row.get("reason") or "제안 누락 · 기존 보유 유지"
    elif intent != "target" or type(weight) is not int or not 0 <= weight <= 10_000:
        row["detail"] = "목표 비중 형식 오류"
    elif not _positive(price):
        row["detail"] = "판단 기준가 없음 · 시세 보충 필요"
    elif any(order["symbol"] == symbol for order in state["open_orders"]):
        row["detail"] = "미체결 주문 대조 필요 · 중복 주문 보류"
    else:
        held = state["positions"].get(symbol, 0)
        if weight == 0:
            if held:
                row.update(side="sell", planned_qty=held, approved_qty=held, approved_bps=0)
            else:
                row.update(status="held", detail="목표 0 · 보유 수량 없음", approved_bps=0)
        else:
            # Positive targets are increases only. Clipping cannot turn them into sales.
            requested = equity * weight // (10_000 * price)
            limit = equity * min(weight, WEIGHT_CAP_BPS) // (10_000 * price)
            planned = max(0, requested - held)
            allowed = min(planned, max(0, min(limit, SHARE_CAP) - held))
            approved = _affordable(cash, price, fee_bps, allowed)
            row.update(planned_qty=planned, approved_qty=approved)
            if approved:
                row.update(side="buy", approved_bps=(held + approved) * price * 10_000 // equity)
                gross = approved * price
                cash -= gross + gross * fee_bps // 10_000
            elif held and requested <= held:
                row.update(status="held", detail="목표 비중 충족 · 추가 매수 없음")
            elif not allowed:
                row["detail"] = "보유 한도 또는 목표 비중 내 추가 매수 가능 수량 0주"
            else:
                row["detail"] = "수수료 포함 주문 가능 현금 부족"
    return cash


def _fill(account, row, tick, state, fee_bps, tax_bps):
    price = tick["price"]
    qty = min(row["approved_qty"], tick["volume"])
    if row["side"] == "buy":
        qty = _affordable(state["available"], price, fee_bps, qty)
    if not qty:
        row.update(status="unfilled", detail="체결 시점 주문 가능 현금 부족")
        return state
    previous_clock = account.clock
    moment = _instant(tick["occurred"])
    try:
        account.clock = lambda: moment
        updated = account.trade(row["symbol"], row["side"], qty, price,
                                request_id=row["decision_id"], expected_version=state["version"],
                                cap=SHARE_CAP, fee_bps=fee_bps, tax_bps=tax_bps,
                                allowed=lambda: True)
    finally:
        account.clock = previous_clock
    receipt = updated["receipts"][-1]
    detail = ["판단 후 첫 체결"]
    if row["approved_qty"] < row["planned_qty"]:
        detail.append("한도·가용액에 맞춰 수량 조정")
    if qty < row["approved_qty"]:
        detail.append("거래량·가용액 내 일부 체결 후 잔량 취소")
    row.update(status="filled", qty=qty, price=price, filled_at=tick["occurred"],
               observed_at=tick["available"], tick_id=tick["id"], fee=receipt["fee"],
               tax=receipt["tax"], order_id=receipt["request_id"], detail=" · ".join(detail))
    return updated


def execute(account, at, decisions, prices, ticks, *, blocked=False, fee_bps=10, tax_bps=20):
    """Return an audit row for every decision, applying fills in observable time order.

    The caller owns an ephemeral Portfolio and supplies a batch in allocation priority
    order. It must explicitly block when *any* mandatory quote is stale or missing.
    """
    if not isinstance(account, Portfolio) or account.db.execute("PRAGMA database_list").fetchone()[2]:
        raise ValueError("격리된 메모리 모의 계좌에서만 재생할 수 있습니다.")
    start = _instant(at)
    if start.second or start.minute % 5:
        raise ValueError("판단 시각은 5분봉 마감에 맞추세요.")
    if (type(fee_bps) is not int or type(tax_bps) is not int or fee_bps < 0 or tax_bps < 0
            or fee_bps + tax_bps > 10_000):
        raise ValueError("수수료율과 세율을 확인하세요.")
    rows = [_result(decision) for decision in decisions]
    symbols = [r.get("symbol") for r in rows]
    ids = [r.get("decision_id") for r in rows]
    state = account.snapshot()
    mandatory = {symbol for symbol, qty in state["positions"].items() if qty}
    mandatory.update(order["symbol"] for order in state["open_orders"])
    gate = ""
    if blocked is not False or state["day"] != start.date().isoformat():
        gate = "계좌 전체 위험 계산 불가 · 주문 차단"
    elif any(order["status"] == "UNKNOWN" for order in state["open_orders"]):
        gate = "접수 미확인 주문 대조 필요"
    elif any(not _positive(prices.get(symbol)) for symbol in mandatory):
        gate = "보유·미체결 종목 평가 가격 누락"
    elif (any(not isinstance(s, str) or not re.fullmatch(r"[0-9]{6}", s) for s in symbols)
          or any(not isinstance(i, str) or not i.strip() or len(i) > 128 for i in ids)
          or len(set(ids)) != len(rows) or len(set(symbols)) != len(rows)):
        gate = "판단 식별자 또는 종목 중복·형식 오류"
    elif any(account.db.execute("SELECT 1 FROM orders WHERE request_id=?", (key,)).fetchone()
             for key in ids):
        gate = "이미 체결된 판단이 포함된 묶음 · 재실행 차단"
    if gate:
        for row in rows:
            row["detail"] = gate
        return rows

    equity = state["cash"] + sum(qty * prices[s] for s, qty in state["positions"].items() if qty)
    cash = state["available"]
    for row in rows:
        cash = _plan(row, state, prices.get(row["symbol"]), equity, cash, fee_bps)

    first = _first_ticks(ticks, start)
    matches = []
    for row in rows:
        if row["approved_qty"]:
            if row["symbol"] not in first:
                row.update(status="unfilled", detail="다음 5분 내 체결 가능 시세 없음")
            else:
                key, tick = first[row["symbol"]]
                matches.append((key, row["symbol"], row, tick))
    for _, _, row, tick in sorted(matches):
        state = _fill(account, row, tick, state, fee_bps, tax_bps)
    return rows


if __name__ == "__main__":
    from contextlib import closing
    import json
    import sys

    sys.stdout.reconfigure(encoding="utf-8")
    at = "2026-12-17T10:00:00+09:00"
    when = "2026-12-17T10:00:01+09:00"
    decision = dict(symbol="005930", intent="target", target_bps=1000,
                    decision_id="p2-1000-005930", reason="가상 10% 진입")
    tick = dict(symbol="005930", market="KRX", day=at[:10], kind="tick", id="print-1", seq=1,
                source="stream", occurred=when, collected=when, available=when,
                price=90_100, volume=30)
    with closing(Portfolio(":memory:", clock=lambda: _instant(at))) as account:
        results = execute(account, at, [decision], {"005930": 90_000}, [tick])
        print(json.dumps(dict(rows=results, cash=account.snapshot()["cash"]), ensure_ascii=False))
