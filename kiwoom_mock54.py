"""Kiwoom REST domestic cash trades. KRX, official simulation domain only.

The launcher supplies a persistent permission and reconciliation journal.
No broker API response bodies, account numbers or credentials escape this module.
"""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import hmac
from http.client import HTTPSConnection
from importlib import import_module
import json
import re
import ssl
from time import monotonic, sleep

if __package__:
    from .kiwoom_adapter import _unique, number, order_number, stock
else:
    from kiwoom_adapter import _unique, number, order_number, stock


_HOST = "mockapi.kiwoom.com"
_SYMBOL = "005930"
_KST = timezone(timedelta(hours=9))
_MAX_BODY = 2 * 1024 * 1024
_READS = {"ka00001", "ka10075", "ka10076", "kt00001", "kt00009", "kt00011", "kt00018"}
_ORDERS = {"submit": "kt10000", "amend": "kt10002", "cancel": "kt10003"}


class MockError(RuntimeError):
    """Only fixed diagnostics and short numeric provider codes can reach callers."""

    def __init__(self, code, tr=""):
        self.code = code
        self.tr = tr
        super().__init__(f"키움 모의 {tr} · {code}")


class Rejected(MockError):
    """Definitive failure response from the broker."""

    def __init__(self, code, tr="", message=""):
        super().__init__(code, tr)
        # Only retain the structured error tag. The text can contain account data.
        text = message if isinstance(message, str) else ""
        tag = re.search(r"(?<![A-Za-z0-9])RC[0-9]{4}(?![0-9])", text)
        detail = re.search(r"\[([0-9]{3,5}):|CODE=([0-9]{3,5})(?![0-9])", text)
        self.reason_code = tag[0] if tag else (detail[1] or detail[2]) if detail else None


class Unknown(MockError):
    """A mutation may have reached the broker. Never repeat it."""


def _ensure(ok, code="response", tr=""):
    if not ok:
        raise MockError(code, tr)


def _num(value, *, signed=False):
    text = value.strip()
    if signed and text.startswith("-"):
        return -number(text[1:])
    return number(text)


def _price(value):
    return abs(_num(value, signed=True))


def _id(value, *, zero=False):
    value = value.strip()
    if zero and (not value or re.fullmatch("[0]{1,7}", value)):
        return "0000000"
    _ensure(re.fullmatch("[0-9]{1,7}", value))
    return order_number(value.zfill(7))


def _parse(tr, reader, *args):
    try:
        return reader(*args)
    except (KeyError, ValueError, TypeError, AttributeError, MockError, OverflowError):
        raise MockError("format", tr) from None


def _quote(row):
    _ensure(stock(row["stk_cd"].strip()) == _SYMBOL)
    price, upper, lower = (_price(row[k]) for k in ("cur_prc", "upl_pric", "lst_pric"))
    _ensure(0 < lower <= price <= upper)
    return dict(price=price, upper=upper, lower=lower)


def _positions(rows):
    result = None
    for row in rows:
        if row["stk_cd"].strip() not in (_SYMBOL, "A" + _SYMBOL):
            continue
        held, sellable = _num(row["rmnd_qty"]), _num(row["trde_able_qty"])
        _ensure(result is None and sellable <= held)
        result = held, sellable
    return result or (0, 0)


def _check_symbol(row):
    _ensure(stock(row["stk_cd"].strip()) == _SYMBOL)
    _ensure(row.get("dmst_stex_tp", "KRX").strip() in ("", "KRX"))
    _ensure(row.get("stex_tp", "1").strip() in ("", "1"))
    _ensure(row.get("stex_tp_txt", "KRX").strip() in ("", "KRX"))
    _ensure(row.get("sor_yn", "N").strip() in ("", "N"))


def _pending(rows):
    result, seen = [], set()
    for row in rows:
        _check_symbol(row)
        order, original = _id(row["ord_no"]), _id(row["orig_ord_no"], zero=True)
        qty, price, remaining = _num(row["ord_qty"]), _price(row["ord_pric"]), _num(row["oso_qty"])
        side = row["io_tp_nm"].strip().lstrip("+-")
        _ensure(side in ("매수", "매도", "매수정정", "매도정정"))
        _ensure(order not in seen and 0 < remaining <= qty)
        seen.add(order)
        result.append(dict(order=order, original=original, symbol=_SYMBOL,
                           side="buy" if side.startswith("매수") else "sell",
                           operation="submit" if original == "0000000" else "amend",
                           qty=qty, price=price, remaining=remaining, fill="0000000",
                           units=0, execution=0, fee=None, tax=None))
    return result


def _history(rows, pending):
    result, seen = [], set()
    open_qty = {p["order"]: p["remaining"] for p in pending}
    for row in rows:
        _check_symbol(row)
        status = row.get("acpt_tp", "").strip()
        _ensure(status in ("", "접수", "확인", "체결", "주문완료"))
        order, original = _id(row["ord_no"]), _id(row["orig_ord_no"], zero=True)
        operation = {"": "submit", "일반": "submit", "정정주문": "amend", "취소주문": "cancel",
                     "정정": "amend", "취소": "cancel"}[row["mdfy_cncl_tp"].strip()]
        side = {"현금매수": "buy", "현금매도": "sell"}[row["io_tp_nm"].strip()]
        qty, price = _num(row["ord_qty"]), _price(row["ord_uv"])
        fill = _id(row["cntr_no"], zero=True)
        # Unfilled acknowledgements may use blanks instead of zeroes.
        units = _num(row["cntr_qty"].strip() or "0")
        execution = _price(row["cntr_uv"].strip() or "0")
        # In mock kt00009 a completed, unfilled leg may echo ord_no in cntr_no.
        # Normalize only explicit zeroes. A positive execution keeps its identifier.
        if (status == "주문완료" and fill == order and not units and not execution
                and row["cntr_qty"].strip() and row["cntr_uv"].strip()):
            fill = "0000000"
        _ensure((operation == "submit") == (original == "0000000") and order != original)
        _ensure((order, fill) not in seen and units <= qty and qty > 0)
        _ensure((units > 0) == (execution > 0) == (fill != "0000000"))
        _ensure(units or status != "체결")
        _ensure(not units or operation != "cancel")
        _ensure(not units or not price or (execution <= price if side == "buy" else execution >= price))
        seen.add((order, fill))
        result.append(dict(order=order, original=original, symbol=_SYMBOL, side=side,
                           operation=operation, qty=qty, price=price, remaining=open_qty.get(order, 0),
                           fill=fill, units=units, execution=execution, fee=None, tax=None))
    return result


def _costs(history, rows):
    # Daily totals without execution IDs cannot be allocated across multiple fills.
    fills = [item for item in history if item["units"]]
    if len(fills) != 1 or fills[0]["units"] != 1 or fills[0]["qty"] != 1:
        return
    item, = fills
    match = None
    other_fill = False
    for row in rows:
        _check_symbol(row)
        order = _id(row["ord_no"])
        units = _num(row["cntr_qty"].strip() or "0")
        if not units:
            continue
        if order != item["order"]:
            other_fill = True
            continue
        _ensure(match is None and units == 1 and item["execution"] == _price(row["cntr_pric"]))
        match = row
    if match is None or other_fill:
        return
    for key, field in (("fee", "tdy_trde_cmsn"), ("tax", "tdy_trde_tax")):
        if match.get(field, "").strip():
            item[key] = _num(match[field])


def _client_class():
    # Resolve only when using the provisioned application. Standalone tests use a fake transport.
    return import_module("modules.argos-data.kiwoom").KiwoomMock


class KiwoomMock54:
    def __init__(self, app_key, app_secret):
        try:
            self._init(_client_class()(app_key, app_secret))
        except Exception:
            raise MockError("credentials", "au10001") from None

    @classmethod
    def from_client(cls, client):
        _ensure(type(client) is _client_class(), "client")
        instance = cls.__new__(cls)
        instance._init(client)
        return instance

    def _init(self, client):
        self._client = client
        self._account = None
        self._submits = 0
        self._changes = set()

    def connect(self):
        try:
            self._client.authenticate()
        except Exception:
            raise MockError("auth", "au10001") from None

    def _post(self, tr, body, key="", *, allowed=None):
        mutation = tr in _ORDERS.values()
        if tr in _READS:
            path = "/api/dostk/acnt"
        elif tr == "ka10001":
            path = "/api/dostk/stkinfo"
        else:
            _ensure(mutation and callable(allowed) and not key, "disabled")
            path = "/api/dostk/ordr"
        client = self._client
        attempted = False
        try:
            with client._rest:
                try:
                    client._authorize()
                except Exception:
                    raise MockError("auth", "au10001") from None
                client._pace(tr)
                delay = client._next.get("mock54", 0) - monotonic()
                if delay > 0:
                    sleep(delay)
                ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                ctx.load_default_certs()
                with closing(HTTPSConnection(_HOST, timeout=5, context=ctx)) as wire:
                    wire.set_debuglevel(0)
                    wire.connect()
                    headers = {"Content-Type": "application/json;charset=UTF-8",
                               "authorization": "Bearer " + client._token, "api-id": tr,
                               "cont-yn": "Y" if key else "N", "next-key": key}
                    encoded = json.dumps(body).encode("ascii")
                    if mutation:
                        try:
                            permit = self._account and allowed() is True
                        except MockError:
                            raise
                        except Exception:
                            raise MockError("gate", tr) from None
                        _ensure(permit, "disabled", tr)
                        attempted = True
                    start = monotonic()
                    client._next["mock54"] = start + .22
                    client._next[tr] = start + 1.05
                    wire.request("POST", path, encoded, headers)
                    with wire.getresponse() as reply:
                        if reply.status != 200:
                            raise MockError(str(reply.status), tr)
                        _ensure(reply.getheader("api-id", tr) == tr, "api", tr)
                        more = reply.getheader("cont-yn", "N")
                        next_key = reply.getheader("next-key", "").strip()
                        _ensure(more in {"N", "Y"} and (more == "Y") == bool(next_key)
                                and re.fullmatch("[ -~]{0,50}", next_key), "page", tr)
                        raw = reply.read(_MAX_BODY + 1)
                        _ensure(len(raw) <= _MAX_BODY, "size", tr)
                        data = json.loads(raw, object_pairs_hook=_unique)
                        code = data["return_code"]
                        _ensure(type(code) in (str, int) and re.fullmatch(r"-?[0-9]{1,6}", str(code)),
                                "code", tr)
                        if str(code) != "0":
                            if mutation and not data.get("ord_no"):
                                raise Rejected(str(code), tr, data.get("return_msg"))
                            raise MockError(str(code), tr)
                        _ensure(not mutation or not next_key, "page", tr)
                        return data, next_key
        except Rejected:
            raise
        except MockError as error:
            if not attempted:
                raise
            raise Unknown(error.code, tr) from None
        except Exception:
            if attempted:
                raise Unknown("unconfirmed", tr) from None
            raise MockError("network_or_format", tr) from None

    def _read(self, tr, body, field=None):
        _ensure(tr in _READS or tr == "ka10001", "disabled")
        key, seen, rows = "", set(), []
        for _ in range(10):
            data, key = self._post(tr, body, key)
            if not field:
                _ensure(not key, "page", tr)
                return data
            page = data.get(field)
            _ensure(type(page) is list and all(type(row) is dict for row in page), "rows", tr)
            rows.extend(page)
            if not key:
                return rows
            _ensure(page and key not in seen, "page", tr)
            seen.add(key)
        raise MockError("page_limit", tr)

    def account(self, *, expected_suffix=None):
        if expected_suffix is not None and not (
                type(expected_suffix) is str and re.fullmatch("[0-9]{4}", expected_suffix)):
            self._account = False
            raise MockError("account_suffix", "ka00001")
        value = self._read("ka00001", {}).get("acctNo")
        _ensure(type(value) is str and re.fullmatch("(?:[0-9]{8}|[0-9]{10})", value.strip()),
                "account", "ka00001")
        # The mobile competition card shows the first eight digits even for ten-digit IDs.
        if expected_suffix is not None and value.strip()[4:8] != expected_suffix:
            self._account = False
            raise MockError("account_mismatch", "ka00001")
        account = hmac.new(self._client._app_secret.encode("ascii"),
                           b"argos.kiwoom.mock54/" + value.strip().encode("ascii"), sha256).hexdigest()
        if self._account not in (None, account):
            self._account = False
            raise MockError("account_changed", "ka00001")
        self._account = account
        return account

    def quote(self, symbol=_SYMBOL):
        _ensure(symbol == _SYMBOL, "symbol")
        return _parse("ka10001", _quote, self._read("ka10001", dict(stk_cd=symbol)))

    def pending(self, symbol=_SYMBOL):
        _ensure(symbol == _SYMBOL, "symbol")
        rows = self._read("ka10075", dict(all_stk_tp="1", trde_tp="0", stk_cd=symbol, stex_tp="1"), "oso")
        return _parse("ka10075", _pending, rows)

    def cash_capacity(self, price, symbol=_SYMBOL):
        """Cash-only quantity for this stock. Buying power is not an order authorization."""
        _ensure(symbol == _SYMBOL and type(price) is int and 0 < price <= 200000, "scope")
        row = self._read("kt00011", dict(stk_cd=symbol, uv=str(price)))
        return _parse("kt00011", lambda: _num(row["min_ord_alowq"]))

    def query(self, symbol=_SYMBOL):
        _ensure(symbol == _SYMBOL, "symbol")
        account = self.account()
        rows = self._read("kt00009", dict(ord_dt=datetime.now(_KST).strftime("%Y%m%d"),
                                          stk_bond_tp="1", mrkt_tp="0", sell_tp="0", qry_tp="0",
                                          stk_cd=symbol, fr_ord_no="", dmst_stex_tp="KRX"),
                          "acnt_ord_cntr_prst_array")
        pending = self.pending(symbol)
        history = _parse("kt00009", _history, rows, pending)
        if any(item["units"] for item in history):
            costs = self._read("ka10076", dict(qry_tp="1", sell_tp="0", stex_tp="1",
                                                stk_cd=symbol, ord_no=""), "cntr")
            _parse("ka10076", _costs, history, costs)
        return dict(self._balances(), account=account, pending=pending, history=history)

    def balances(self):
        """Explicit read-only balance refresh. Does not query or submit any orders."""
        account = self.account()
        return dict(self._balances(), account=account)

    def _balances(self):
        positions = self._read("kt00018", dict(qry_tp="1", dmst_stex_tp="KRX"), "acnt_evlt_remn_indv_tot")
        held, sellable = _parse("kt00018", _positions, positions)
        funds = self._read("kt00001", dict(qry_tp="3"))
        cash, available = _parse("kt00001", lambda: (_num(funds["d2_entra"], signed=True),
                                                       _num(funds["ord_alow_amt"], signed=True)))
        deposit = _parse("kt00001", lambda: _num(funds["entr"], signed=True)) if funds.get("entr") else None
        return dict(cash=cash, available=available, held=held, sellable=sellable, deposit=deposit)

    def send(self, operation, side, symbol, qty, price, *, original=None, root=None, allowed):
        """Transmit exactly once. The journal's gate runs after TLS and pacing, just before POST."""
        _ensure(type(operation) is str and operation in _ORDERS and side == "buy" and symbol == _SYMBOL
                and type(qty) is int and qty == 1 and type(price) is int and 0 <= price <= 200000
                and (price > 0 or operation == "cancel") and callable(allowed) and self._account,
                "disabled")
        tr = _ORDERS[operation]
        body = dict(dmst_stex_tp="KRX", stk_cd=_SYMBOL)
        if operation == "submit":
            _ensure(original is None and root is None, "original")
            body.update(ord_qty="1", ord_uv=str(price), trde_tp="0", cond_uv="")
        else:
            _parse(tr, order_number, root)
            body.update(orig_ord_no=_parse(tr, order_number, original))
            if operation == "amend":
                body.update(mdfy_qty="1", mdfy_uv=str(price), mdfy_cond_uv="")
            else:
                body.update(cncl_qty="1")

        def arm():
            # Extra in-memory ceiling. The durable, cross-restart limit belongs to the caller.
            if operation == "submit":
                _ensure(self._submits < 2, "limit", tr)
            else:
                _ensure((operation, original) not in self._changes, "duplicate", tr)
            if allowed() is not True:
                return False
            if operation == "submit":
                self._submits += 1
            else:
                self._changes.add((operation, original))
            return True

        data, _ = self._post(tr, body, allowed=arm)
        try:
            order = order_number(data["ord_no"])
            if operation == "submit":
                _ensure(data["dmst_stex_tp"] == "KRX")
            else:
                _ensure(data.get("dmst_stex_tp", "KRX") == "KRX")
                field = "mdfy_qty" if operation == "amend" else "cncl_qty"
                _ensure(data["base_orig_ord_no"] == root and _num(data[field]) == qty
                        and order not in (original, root))
            return order
        except (KeyError, TypeError, ValueError, AttributeError, MockError):
            raise Unknown("ack", tr) from None
