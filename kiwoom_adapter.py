"""Kiwoom cash-order wire subset. Synthetic credentials and in-process fixture only."""
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta
from http.client import HTTPConnection, HTTPException
import json
import re

if __package__:
    from .kiwoom_fixture import Fixture, ACCOUNT, DAY, ORDERS, QUERIES
else:
    from kiwoom_fixture import Fixture, ACCOUNT, DAY, ORDERS, QUERIES


class Unknown(RuntimeError):
    """No definitive acknowledgement. Never repeat the mutation."""


def check(condition):
    if not condition:
        raise ValueError("키움 규격 로컬 대조 불일치")


def number(value, minimum=0):
    check(type(value) is str and re.fullmatch(r"[+]?[0-9]{1,18}", value))
    result = int(value)
    check(minimum <= result < 2**53)
    return result


def order_number(value):
    check(type(value) is str and re.fullmatch(r"[0-9]{7}", value) and value != "0000000")
    return value


def stock(value):
    check(type(value) is str and re.fullmatch("A?[0-9]{6}", value))
    return value[-6:]


def _unique(items):
    result = dict(items)
    check(len(result) == len(items))
    return result


def _code(response):
    code = response.get("return_code")
    check(type(code) is int)
    return code


@dataclass(frozen=True)
class Activity:
    order: str
    original: str
    symbol: str
    side: str
    operation: str
    qty: int
    price: int
    fill: str
    units: int
    execution: int

    def __post_init__(self):
        order_number(self.order)
        if self.operation == "submit":
            check(self.original == "0000000")
        else:
            check(order_number(self.original) != self.order)
        if self.units:
            order_number(self.fill)
            check(self.operation != "cancel" and self.units <= self.qty and self.execution > 0)
        else:
            check(not self.execution and self.fill == "0000000")

    @classmethod
    def from_query(cls, row):
        check(row["dmst_stex_tp"] == "KRX" and row["trde_tp"] == "지정가" and row["acpt_tp"] == "접수")
        return cls(row["ord_no"], row["orig_ord_no"], stock(row["stk_cd"]),
                   {"현금매수": "buy", "현금매도": "sell"}[row["io_tp_nm"]],
                   {"": "submit", "정정주문": "amend", "취소주문": "cancel"}[row["mdfy_cncl_tp"]],
                   number(row["ord_qty"], 1), number(row["ord_uv"], 1), row["cntr_no"],
                   number(row["cntr_qty"]), number(row["cntr_uv"], 0))

    @property
    def fee(self):
        return self.units * self.execution * 10 // 10000

    @property
    def tax(self):
        return self.units * self.execution * (20 if self.side == "sell" else 0) // 10000


def notices(message):
    """Validate the whole REAL envelope. FID 911 is cumulative, 915 is incremental."""
    check(message["trnm"] == "REAL" and type(message["data"]) is list and message["data"])
    events = []
    for item in message["data"]:
        values = item["values"]
        check(item["type"] == "00" and values["9201"] == ACCOUNT and values["2134"] == "1"
              and values["922"] == "00" and values["2136"] == "N")
        side = {"1": "sell", "2": "buy"}[values["907"]]
        name = "매수" if side == "buy" else "매도"
        operation = {name: "submit", name + "정정": "amend",
                     name + "취소": "cancel"}[values["905"].removeprefix("+").removeprefix("-")]
        filled = values["913"] == "체결"
        check(filled or values["913"] == ("접수" if operation == "submit" else "확인"))
        event = Activity(values["9203"], values["904"], stock(values["9001"]), side, operation,
                         number(values["900"], 1), number(values["901"], 1),
                         values["909"] if filled else "0000000",
                         number(values["915"], 1) if filled else 0, number(values["914"], 1) if filled else 0)
        remaining = number(values["902"])
        if filled:
            check(event.units <= number(values["911"]) == event.qty - remaining
                  and number(values["938"]) == event.fee and number(values["939"]) == event.tax)
        else:
            check(remaining == (0 if operation == "cancel" else event.qty))
        events.append((event, remaining))
    return events


class LoopbackAdapter:
    """A deliberately closed transport: no URL, proxy, profile, key or account parameters."""

    def __init__(self, fixture):
        check(type(fixture) is Fixture and fixture.port is not None)
        self.fixture = fixture
        self.token = self.expiry = None

    def _post(self, api, body, key=""):
        fixture = self.fixture
        # Model a shared conservative budget on the fixture's clock, including pagination.
        fixture.elapsed_ms = max(fixture.elapsed_ms, fixture.last_call + 210)
        headers = {"Content-Type": "application/json;charset=UTF-8", "X-Argos-Fixture": fixture.nonce}
        if api == "au10001":
            path = "/oauth2/token"
        else:
            check(api in ORDERS + QUERIES and self.token)
            headers.update({"authorization": "Bearer " + self.token, "api-id": api,
                            "cont-yn": "Y" if key else "N", "next-key": key})
            path = "/api/dostk/ordr" if api in ORDERS else "/api/dostk/acnt"
        check(type(fixture.port) is int and 0 < fixture.port <= 65535)
        with closing(HTTPConnection("127.0.0.1", fixture.port, timeout=2)) as conn:
            conn.request("POST", path, json.dumps(body).encode(), headers)
            response = conn.getresponse()
            check(response.status == 200 and response.getheader("api-id") == api)
            more, key = response.getheader("cont-yn"), response.getheader("next-key", "")
            check(more == ("Y" if key else "N") and re.fullmatch("[0-9]{0,50}", key))
            payload = response.read(1_048_577)
            check(len(payload) <= 1_048_576)
            data = json.loads(payload, object_pairs_hook=_unique)
            check(type(data) is dict)
            return data, key

    def connect(self):
        if self.token and self.expiry > self.fixture.now + timedelta(seconds=30):
            return
        data, key = self._post("au10001", dict(grant_type="client_credentials",
                                               appkey="fixture", secretkey="fixture"))
        check(_code(data) == 0 and not key and data["token_type"].lower() == "bearer"
              and re.fullmatch("[a-f0-9]{32}", data["token"]))
        expiry = datetime.strptime(data["expires_dt"], "%Y%m%d%H%M%S").replace(tzinfo=DAY.tzinfo)
        check(expiry > self.fixture.now + timedelta(seconds=30))
        for message in [dict(trnm="LOGIN", token=data["token"]),
                        dict(trnm="REG", grp_no="1", refresh="1", data=[dict(item=[""], type=["00"])])]:
            reply = self.fixture.realtime(message)
            check(_code(reply) == 0 and reply["trnm"] == message["trnm"])
        self.token, self.expiry = data["token"], expiry

    def send(self, operation, side, symbol, qty, price, *, original=None, root=None, allowed):
        """Return a confirmed local order number or None for the fixture's explicit rejection."""
        check(stock(symbol) == symbol and side in ("buy", "sell") and type(qty) is int and 1 <= qty <= 10
              and type(price) is int and 0 < price < 10**10)
        body = dict(dmst_stex_tp="KRX", stk_cd=symbol)
        if operation == "submit":
            api = "kt10000" if side == "buy" else "kt10001"
            check(original is None and root is None)
            body.update(ord_qty=str(qty), ord_uv=str(price), trde_tp="0", cond_uv="")
        else:
            order_number(root)
            body.update(orig_ord_no=order_number(original))
            if operation == "amend":
                api = "kt10002"
                body.update(mdfy_qty=str(qty), mdfy_uv=str(price), mdfy_cond_uv="")
            else:
                check(operation == "cancel")
                api = "kt10003"
                body.update(cncl_qty=str(qty))
        self.connect()
        self.fixture.elapsed_ms = max(self.fixture.elapsed_ms, self.fixture.last_call + 210)
        check(allowed() is True)
        try:
            result, key = self._post(api, body)
            check(not key)
            if _code(result) == 9001 and not result.get("ord_no"):
                return None
            check(_code(result) == 0)
            if operation == "submit":
                check(result["dmst_stex_tp"] == "KRX")
            else:
                field = "mdfy_qty" if operation == "amend" else "cncl_qty"
                check(root == result["base_orig_ord_no"] and number(result[field]) == qty)
            return order_number(result["ord_no"])
        except (HTTPException, OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
            raise Unknown("접수 결과 미확인 · 재전송 금지") from None

    def pages(self, api, body, field):
        check(api in QUERIES)
        key, rows, seen = "", [], set()
        for _ in range(64):
            self.connect()
            data, next_key = self._post(api, body, key)
            if _code(data) == 401:  # Only an idempotent read can be retried.
                self.token = None
                self.connect()
                data, next_key = self._post(api, body, key)
            check(_code(data) == 0)
            if field is None:
                check(not next_key)
                return data
            page = data[field]
            check(type(page) is list and all(type(r) is dict for r in page))
            rows.extend(page)
            if not next_key:
                return rows
            check(page and next_key not in seen)
            seen.add(next_key)
            key = next_key
        raise ValueError("조회 범위 확인 필요")

    def query(self):
        activity = self.pages("kt00009", dict(ord_dt=DAY.strftime("%Y%m%d"), stk_bond_tp="1",
                                               mrkt_tp="0", sell_tp="0", qry_tp="0", stk_cd="",
                                               fr_ord_no="", dmst_stex_tp="KRX"), "acnt_ord_cntr_prst_array")
        open_rows = self.pages("ka10075", dict(all_stk_tp="0", trde_tp="0", stk_cd="", stex_tp="1"), "oso")
        positions = self.pages("kt00018", dict(qry_tp="1", dmst_stex_tp="KRX"), "acnt_evlt_remn_indv_tot")
        funds = self.pages("kt00001", dict(qry_tp="2"), None)
        pending = {}
        for row in open_rows:
            order = order_number(row["ord_no"])
            check(order not in pending and row["stex_tp"] == "1")
            pending[order] = (stock(row["stk_cd"]), {"+매수": "buy", "-매도": "sell"}[row["io_tp_nm"]],
                              number(row["ord_qty"], 1), number(row["ord_pric"], 1), number(row["oso_qty"], 1))
        held, sellable = {}, {}
        for row in positions:
            symbol = stock(row["stk_cd"])
            check(symbol not in held)
            held[symbol], sellable[symbol] = number(row["rmnd_qty"], 1), number(row["trde_able_qty"])
            check(held[symbol] >= sellable[symbol])
        return dict(history=[Activity.from_query(row) for row in activity], pending=pending,
                    positions=held, sellable=sellable, cash=number(funds["entr"]),
                    available=number(funds["ord_alow_amt"]))
