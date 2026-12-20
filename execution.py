"""One offline five-minute decision batch against an isolated paper account."""
from datetime import datetime, timedelta
import re

if __package__:
    from .portfolio import MAX_INTEGER, Portfolio
else:
    from portfolio import MAX_INTEGER, Portfolio


SHARE_CAP = 10
WEIGHT_CAP_BPS = 1_000
INTENT_V2 = "intent.v2"
_WEIGHTED = ("INCREASE_TO", "REDUCE_TO", "REBALANCE_TO")
_UNWEIGHTED = ("KEEP", "ABSTAIN", "EXIT")
_LEGACY_ORIGIN = {"KEEP":"keep", "ABSTAIN":"missing", "INCREASE_TO":"target", "EXIT":"target"}
_FIELDS = {"contract", "original_intent", "intent", "target_bps", "reason", "symbol", "decision_id"}


def _instant(value):
    # Never silently truncate a tick more precise than the order boundary.
    if not isinstance(value, str) or not re.fullmatch(
            r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?\+09:00", value, re.ASCII):
        raise ValueError("한국 시각은 초 또는 마이크로초 이내로 지정하세요.")
    return datetime.fromisoformat(value)


def _positive(value):
    return type(value) is int and 0 < value <= MAX_INTEGER


def _first_ticks(ticks, start, order_at):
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
        if not order_at < occurred <= collected <= available < end or available.date() != start.date():
            continue
        if "ingest_seq" in tick and (type(tick["ingest_seq"]) is not int
                                     or not 0 <= tick["ingest_seq"] <= 2**53 - 1):
            continue
        key = (available, tick.get("ingest_seq", -1), occurred, tick["seq"], tick["id"])
        symbol = tick["symbol"]
        if symbol not in first or key < first[symbol][0]:
            first[symbol] = key, tick
    return first


def _affordable(cash, price, fee_bps, qty):
    # At most SHARE_CAP attempts. Use the same per-fill integer rounding as Portfolio.
    while qty and qty * price + qty * price * fee_bps // 10_000 > cash:
        qty -= 1
    return qty


def _valid_intent(decision):
    """Revalidate at the execution boundary, independent of the proposing module."""
    action = decision.get("intent")
    original = decision.get("original_intent", action)
    reason = decision.get("reason")
    weight = decision.get("target_bps")
    if (decision.get("contract", INTENT_V2) != INTENT_V2 or not decision.keys() <= _FIELDS
            or not isinstance(action, str) or not isinstance(original, str)
            or not isinstance(reason, str) or not reason.strip() or not reason.isprintable()
            or (original != action and original != _LEGACY_ORIGIN.get(action))):
        return False
    if action in _WEIGHTED:
        return type(weight) is int and 1 <= weight <= 10_000
    return action in _UNWEIGHTED and weight is None


def _result(decision, risk_cap_bps):
    # Keep the serialized legacy row shape for existing replay checksums.
    if not isinstance(decision, dict):
        raise ValueError("매매 제안은 객체여야 합니다.")
    action = decision.get("intent")
    if "contract" in decision or "original_intent" in decision or action in _WEIGHTED + _UNWEIGHTED:
        valid = _valid_intent(decision)
        decision = {key:value for key, value in decision.items() if key in _FIELDS}
        decision.setdefault("contract", INTENT_V2)
        decision.setdefault("original_intent", action)
        decision.setdefault("target_bps", None)
        decision.update(direction=None, risk_cap_bps=risk_cap_bps,
                        risk_reason="account_blocked" if valid else "invalid_intent")
    return dict(decision, status="blocked", side=None, qty=0, price=None, filled_at=None,
                observed_at=None, tick_id=None, fee=0, tax=0, detail="", order_id=None,
                planned_qty=0, approved_qty=0, approved_bps=None)


def _plan(row, state, price, equity, cash, fee_bps, risk_cap_bps):
    """Allocate the known buying power before examining any future prices."""
    symbol = row["symbol"]
    intent, weight = row.get("intent"), row.get("target_bps")
    explicit = "contract" in row

    def finish(code, detail="", **fields):
        row.update(detail=detail, **fields)
        if explicit:
            row["risk_reason"] = code
        return cash

    if explicit:
        if row["risk_reason"] == "invalid_intent":
            return finish("invalid_intent", "매매 의도·원본·규격 또는 목표 비중 오류")
    elif intent == "keep" and weight is None:
        intent = "KEEP"
    elif intent == "missing":
        intent = "ABSTAIN"
    elif intent == "target" and type(weight) is int and 0 <= weight <= 10_000:
        intent = "INCREASE_TO" if weight else "EXIT"
    else:
        return finish("invalid_intent", "목표 비중 형식 오류")

    if intent == "KEEP":
        return finish("kept", row.get("reason") or "유지 · 주문 변경 없음", status="held")
    if intent == "ABSTAIN":
        return finish("abstained", row.get("reason") or "제안 누락 · 기존 보유 유지")
    if not _positive(price):
        return finish("no_price", "판단 기준가 없음 · 시세 보충 필요")

    # Fix direction against the requested target, before applying any risk ceiling.
    held = state["positions"].get(symbol, 0)
    requested = 0 if intent == "EXIT" else equity * weight // (10_000 * price)
    delta = requested - held
    if intent == "INCREASE_TO":
        delta = max(0, delta)
    elif intent == "REDUCE_TO":
        delta = min(0, delta)
    if explicit:
        row.update(direction="buy" if delta > 0 else "sell" if delta < 0 else None,
                   planned_qty=abs(delta))
    if any(order["symbol"] == symbol for order in state["open_orders"]):
        return finish("pending", "미체결 주문 대조 필요 · 중복 주문 보류")
    if delta < 0:
        if intent != "EXIT" and not requested:
            return finish("below_lot", "목표가 1주 미만 · 전량 청산은 EXIT로 지정")
        return finish("approved", side="sell", planned_qty=-delta, approved_qty=-delta,
                      approved_bps=requested * price * 10_000 // equity)
    if intent == "EXIT":
        return finish("at_target", "목표 0 · 보유 수량 없음", status="held", approved_bps=0)
    if not delta and (held or intent == "REDUCE_TO"):
        detail = "목표 비중 충족 · 추가 매수 없음" if intent == "INCREASE_TO" else "목표 범위 내 · 변경 없음"
        return finish("at_target", detail, status="held")
    limit = equity * min(weight, risk_cap_bps) // (10_000 * price)
    allowed = min(delta, max(0, min(limit, SHARE_CAP) - held))
    approved = _affordable(cash, price, fee_bps, allowed)
    row.update(planned_qty=delta, approved_qty=approved)
    if not allowed:
        return finish("cap" if requested else "below_lot", "보유 한도 또는 목표 비중 내 추가 매수 가능 수량 0주")
    if not approved:
        return finish("cash", "수수료 포함 주문 가능 현금 부족")
    gross = approved * price
    cash -= gross + gross * fee_bps // 10_000
    return finish("approved" if approved == delta else "reduced", side="buy",
                  approved_bps=(held + approved) * price * 10_000 // equity)


class _PermissionLost(ValueError):
    """Abort this isolated order at the ledger's final commit gate."""


def _allow_offline():
    return True


def _fill(account, row, tick, state, fee_bps, tax_bps, cap, allowed):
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
                                cap=cap, fee_bps=fee_bps, tax_bps=tax_bps, allowed=allowed)
    except _PermissionLost:
        row.update(status="blocked", side=None, approved_qty=0, approved_bps=None,
                   detail="최종 주문 허가 만료 · 주문 차단")
        if "contract" in row:
            row["risk_reason"] = "account_blocked"
        return state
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


def execute(account, at, decisions, prices, ticks, *, blocked=False, fee_bps=10, tax_bps=20,
            order_at=None, risk_cap_bps=WEIGHT_CAP_BPS, allowed=_allow_offline):
    """Return an audit row for every decision, applying fills in observable time order.

    The caller owns an ephemeral Portfolio and supplies a batch in allocation priority
    order. It must explicitly block when *any* mandatory quote is stale or missing.
    The interval ends five minutes after the candle close, not after order_at.
    """
    if not isinstance(account, Portfolio) or account.db.execute("PRAGMA database_list").fetchone()[2]:
        raise ValueError("격리된 메모리 모의 계좌에서만 재생할 수 있습니다.")
    start = _instant(at)
    if start.second or start.microsecond or start.minute % 5:
        raise ValueError("기준 시각은 5분봉 마감에 맞추세요.")
    earliest = start if order_at is None else _instant(order_at)
    if (earliest.date() != start.date()
            or not timedelta(0) <= earliest - start < timedelta(minutes=5)):
        raise ValueError("주문 가능 시각은 같은 날 봉 마감 이상, 다음 5분 경계 미만이어야 합니다.")
    if (type(fee_bps) is not int or type(tax_bps) is not int or fee_bps < 0 or tax_bps < 0
            or fee_bps + tax_bps > 10_000):
        raise ValueError("수수료율과 세율을 확인하세요.")
    if type(risk_cap_bps) is not int or not 0 <= risk_cap_bps <= WEIGHT_CAP_BPS:
        raise ValueError("증액 한도는 0~1,000bp 사이의 정수여야 합니다.")
    rows = [_result(decision, risk_cap_bps) for decision in decisions]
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
    elif not callable(allowed) or allowed() is not True:
        gate = "주문 허가 없음 · 주문 차단"
    if gate:
        for row in rows:
            row["detail"] = gate
        return rows

    revoked = False

    def permitted():
        # A later permit cannot revive the remaining decisions from a stopped batch.
        nonlocal revoked
        if revoked or allowed() is not True:
            revoked = True
            raise _PermissionLost()
        return True

    equity = state["cash"] + sum(qty * prices[s] for s, qty in state["positions"].items() if qty)
    cash = state["available"]
    limits = {}
    for row in rows:
        price = prices.get(row["symbol"])
        cash = _plan(row, state, price, equity, cash, fee_bps, risk_cap_bps)
        if row["side"] == "buy":
            # Recheck the frozen risk ceiling inside the ledger, using the original mark.
            limits[row["symbol"]] = min(SHARE_CAP, equity * risk_cap_bps // (10_000 * price))

    first = _first_ticks(ticks, start, earliest)
    matches = []
    for row in rows:
        if row["approved_qty"]:
            if row["symbol"] not in first:
                row.update(status="unfilled", detail="다음 5분 내 체결 가능 시세 없음")
            else:
                key, tick = first[row["symbol"]]
                matches.append((key, row["symbol"], row, tick))
    for _, symbol, row, tick in sorted(matches):
        state = _fill(account, row, tick, state, fee_bps, tax_bps,
                      limits.get(symbol, SHARE_CAP), permitted)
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
