"""Independent USD paper ledgers. Quotes, snapshots and FX never change a KR order ledger."""
from decimal import Decimal, ROUND_HALF_UP, localcontext
import re


def require(ok):
    if not ok:
        raise ValueError("모의 잔고 또는 환율을 확인하세요.")


def number(value, signed=False):
    require(type(value) is str and re.fullmatch(r"-?[0-9]{1,14}(?:\.[0-9]{1,12})?",value))
    result = Decimal(value)
    require(signed or result >= 0)
    return result


def rounded(value, places="0.01"):
    return format(value.quantize(Decimal(places),rounding=ROUND_HALF_UP),"f")


def convert(rate, fee_bps, at):
    require(type(rate) is str and re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,4})?", rate)
            and number(rate) > 0 and type(fee_bps) is int and 0 <= fee_bps <= 1000)
    return dict(rate=rate, fee_bps=fee_bps, at=at)


def snapshot(provider, raw, expected_suffix, at):
    """Verify identity before projecting an allowlist. Do not expose full account IDs."""
    account = raw["account"]
    require(provider in ("kiwoom","alpaca") and raw["currency"] == "USD"
            and type(expected_suffix) is str and re.fullmatch(r"[A-Z0-9]{4}",expected_suffix)
            and type(account) is str)
    if provider == "kiwoom":
        require(re.fullmatch(r"[0-9]{8}(?:[0-9]{2})?",account) and account[4:8] == expected_suffix)
    else:
        require(re.fullmatch(r"[a-zA-Z0-9-]{4,64}",account) and account.upper().endswith(expected_suffix))
    cash = number(raw["cash"], True)
    available = None if raw["available"] is None else str_fixed(number(raw["available"]))
    positions = {}
    require(type(raw["positions"]) is list and len(raw["positions"]) <= 1000)
    with localcontext() as ctx:
        ctx.prec = 60
        value = cash
        for row in raw["positions"]:
            code = row["symbol"]
            require(type(code) is str and re.fullmatch(r"[A-Z]{1,5}(?:[.-][A-Z])?",code)
                    and code not in positions)
            quantity, price, avg = number(row["qty"],True), number(row["price"]), number(row["avg"])
            require(quantity != 0 and price > 0)
            value += quantity * price
            positions[code] = dict(symbol=code, qty=str_fixed(quantity), price=str_fixed(price),
                                   avg=str_fixed(avg), value=rounded(quantity*price),
                                   unrealized=rounded((price-avg)*quantity))
        estimated = raw["equity"] is None
        equity = rounded(value if estimated else number(raw["equity"],True))
    return dict(suffix=expected_suffix, at=at, cash=str_fixed(cash), available=available,
                equity=equity, estimated=estimated, positions=[positions[k] for k in sorted(positions)])


def str_fixed(value):
    return format(value,"f")


def totals(accounts, fx, domestic=None):
    """Gross reference value. FX fee is illustrative and never debited to an account."""
    included = [x for x in accounts.values() if x is not None]
    if not included:
        return None
    usd = sum(number(a["equity"],True) for a in included)
    require(domestic is None or type(domestic) is int)
    out = dict(usd=rounded(usd), providers=len(included), krw=None, fee=None, net=None,
               local_krw=str(domestic) if domestic is not None else None, combined_krw=None)
    if fx["rate"]:
        convert(**fx)
        gross = usd * number(fx["rate"])
        fee = Decimal(rounded(abs(gross) * fx["fee_bps"]/10000,"1"))
        whole = Decimal(rounded(gross,"1"))
        out.update(krw=str_fixed(whole),fee=str_fixed(fee),net=str_fixed(whole-fee),
                   combined_krw=str_fixed(whole+domestic) if domestic is not None else None)
    return out
