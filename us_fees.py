"""Compare two user-supplied fee schedules at a single USD entry and exit price."""
from decimal import Context, Decimal, ROUND_HALF_UP, localcontext
import re


_FIELDS = ("bps", "minimum", "per_share", "extras")
_CENT = Decimal("0.01")
_BP = Decimal("0.0001")


def _amount(text):
    if type(text) is not str or not re.fullmatch(r"[0-9]{1,14}(?:[.][0-9]{1,12})?", text):
        raise ValueError("가격과 비용은 음수가 아닌 십진 문자열로 입력하세요.")
    return Decimal(text)


def _row(provider, terms, principal, qty):
    if type(terms) is not dict or terms.keys() != set(_FIELDS):
        raise ValueError("두 증권사의 요율, 최소 비용, 주당 비용, 매도 기타 비용이 모두 필요합니다.")
    bps, minimum, per_share, extras = (_amount(terms[field]) for field in _FIELDS)
    base = max(minimum, principal * bps / 10000 + per_share * qty)
    # Round each side only once, after adding any sell-only cost.
    buy = base.quantize(_CENT)
    sell = (base + extras).quantize(_CENT)
    total = buy + sell
    cost_bps = (total * 10000 / principal).quantize(_BP)
    return dict(provider=provider, buy=format(buy, "f"), sell=format(sell, "f"),
                total=format(total, "f"), breakeven_bps=format(cost_bps, "f"))


def calculate(price, qty, kiwoom, alpaca):
    """breakeven_bps expresses round-trip fees relative to the purchase principal."""
    unit_price = _amount(price)
    if unit_price <= 0 or type(qty) is not int or not 1 <= qty < 2**53:
        raise ValueError("주가는 양수로, 수량은 1주 이상의 정수로 입력하세요.")
    # Allow the full product of two 26-digit decimals and a safe JSON integer.
    with localcontext(Context(prec=100, rounding=ROUND_HALF_UP)):
        principal = unit_price * qty
        rows = [_row(provider, terms, principal, qty)
                for provider, terms in (("kiwoom", kiwoom), ("alpaca", alpaca))]
    return dict(price=price, qty=qty, kiwoom=kiwoom.copy(), alpaca=alpaca.copy(), rows=rows)
