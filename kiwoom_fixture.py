"""Local wire fixtures for the isolated KRX cash-order contract test."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import secrets
from socketserver import TCPServer
import threading

if __package__:
    from .broker import MockBroker
else:
    from broker import MockBroker


HOST = "127.0.0.1"
ACCOUNT = "0000000000"   # Fixture scope, never an input.
DAY = datetime(2026, 12, 18, 9, 10, 2, tzinfo=timezone(timedelta(hours=9)))
ORDERS = ("kt10000", "kt10001", "kt10002", "kt10003")
QUERIES = ("ka10075", "kt00009", "kt00018", "kt00001")
AUTH = "/oauth2/token"
ORDER = "/api/dostk/ordr"
ACCOUNT_QUERY = "/api/dostk/acnt"


def _id(key):
    return f"{int(key[1:]):07d}" if key else "0000000"


def _notice(event, order):
    kind = event["kind"]
    side = "매수" if event["action"] == "buy" else "매도"
    suffix = dict(submit="", amend="정정", cancel="취소")[event["op"]]
    status = dict(accepted="접수", amended="확인", cancelled="확인", fill="체결")[kind]
    values = {"9201": ACCOUNT, "9203": _id(event["order_id"]), "9001": "A" + event["symbol"],
              "900": str(order["cancelled_qty"] if kind == "cancelled" else order["qty"]), "901": str(order["price"]),
              "902": str(event["remaining"]), "904": _id(event["original_order_id"]),
              "905": side + suffix, "907": "2" if side == "매수" else "1", "913": status,
              "2134": "1", "2136": "N", "922": "00", "908": "091003"}
    if kind == "fill":
        values.update({"909": _id(event["fill_id"]), "911": str(event["cumulative_qty"]),
                       "914": str(event["price"]), "915": str(event["qty"]),
                       "938": str(event["fee"]), "939": str(event["tax"])})
    return dict(trnm="REAL", data=[dict(type="00", item="", values=values)])


def _activity(event, order):
    return dict(ord_no=_id(event["order_id"]), orig_ord_no=_id(event["original_order_id"]),
                stk_cd="A" + event["symbol"], ord_uv=str(order["price"]),
                ord_qty=str(order["cancelled_qty"] if event["kind"] == "cancelled" else order["qty"]),
                io_tp_nm="현금매수" if event["action"] == "buy" else "현금매도",
                dmst_stex_tp="KRX", trde_tp="지정가", acpt_tp="접수",
                mdfy_cncl_tp=dict(submit="", amend="정정주문", cancel="취소주문")[event["op"]],
                cntr_no=_id(event.get("fill_id")), cntr_qty=str(event["qty"] if event["kind"] == "fill" else 0),
                cntr_uv=str(event["price"] if event["kind"] == "fill" else 0))


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def setup(self):
        super().setup()
        self.connection.settimeout(1)

    def do_POST(self):
        fixture = self.server.fixture
        try:
            if (self.headers.get("X-Argos-Fixture") != fixture.nonce
                    or self.headers.get("Host") != f"{HOST}:{self.server.server_port}"
                    or self.headers.get("Content-Type") != "application/json;charset=UTF-8"):
                raise ValueError
            n = int(self.headers["Content-Length"])
            if not 0 < n <= 4096:
                raise ValueError
            body = json.loads(self.rfile.read(n))
            reply = fixture.post(self.path, self.headers, body)
            if reply is None:  # Drop after the exchange has committed the order.
                return
            result, next_key = reply
            data = json.dumps(result, ensure_ascii=False).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json;charset=UTF-8")
            self.send_header("api-id", self.headers.get("api-id", "au10001"))
            self.send_header("cont-yn", "Y" if next_key else "N")
            self.send_header("next-key", next_key)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError):
            self.close_connection = True


class _Server(HTTPServer):
    allow_reuse_address = False

    def server_bind(self):
        # No hostname or reverse DNS lookup is needed for this local-only service.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address

    def handle_error(self, request, client_address):
        # No headers, frames or protocol bodies in tracebacks.
        pass


class Fixture:
    """A single synthetic account per exercise. The only server binds an ephemeral loopback port."""

    def __init__(self, scenario="normal"):
        if scenario not in ("normal", "unknown", "reject"):
            raise ValueError
        self.scenario = scenario
        self.broker = MockBroker()
        self.nonce = secrets.token_hex(16)
        self.port = self.token = self.expires = None
        self.notices = []
        self.calls = []
        self.elapsed_ms = 0
        self.last_call = -1000
        self.registered = self.logged_in = False

    @property
    def now(self):
        return DAY + timedelta(milliseconds=self.elapsed_ms)

    @contextmanager
    def running(self):
        with _Server((HOST, 0), _Handler) as server:
            server.fixture = self
            self.port = server.server_port
            worker = threading.Thread(target=server.serve_forever, args=(.01,), daemon=True)
            worker.start()
            try:
                yield self
            finally:
                server.shutdown()
                worker.join()
                self.port = self.token = None

    def post(self, path, headers, body):
        if self.elapsed_ms - self.last_call < 200:
            return dict(return_code=429), ""
        self.last_call = self.elapsed_ms
        if path == AUTH and body == dict(grant_type="client_credentials", appkey="fixture", secretkey="fixture"):
            self.calls.append("au10001")
            self.token = secrets.token_hex(16)
            self.expires = self.now + timedelta(hours=1)
            self.registered = self.logged_in = False
            return dict(token=self.token, token_type="Bearer", return_code=0,
                        expires_dt=self.expires.strftime("%Y%m%d%H%M%S")), ""
        api = headers["api-id"]
        self.calls.append(api)
        if (not self.token or self.now >= self.expires
                or headers.get("authorization") != "Bearer " + self.token):
            return dict(return_code=401), ""
        key = headers["next-key"]
        if headers["cont-yn"] != ("Y" if key else "N"):
            raise ValueError
        if api in ORDERS and path == ORDER and not key and self.registered:
            return self.order(api, body)
        if api in QUERIES and path == ACCOUNT_QUERY:
            return self.page(api, body, key)
        raise ValueError

    def realtime(self, message):
        op = message["trnm"]
        if op == "LOGIN" and self.token and message["token"] == self.token and self.now < self.expires:
            self.logged_in = True
            return dict(trnm=op, return_code=0)
        if (self.logged_in and self.token and self.now < self.expires
                and message == dict(trnm="REG", grp_no="1", refresh="1", data=[dict(item=[""], type=["00"])])):
            self.registered = True
            return dict(trnm=op, return_code=0)
        raise ValueError

    def order(self, api, body):
        book = self.broker
        s = book.state
        if body["dmst_stex_tp"] != "KRX":
            raise ValueError
        key = f"order-{len(s['commands']) + 1}"
        if api in ("kt10000", "kt10001"):
            if set(body) != {"dmst_stex_tp", "stk_cd", "ord_qty", "ord_uv", "trde_tp", "cond_uv"}:
                raise ValueError
            if body["trde_tp"] != "0" or body["cond_uv"]:
                raise ValueError
            book.submit(key, body["stk_cd"], "buy" if api == "kt10000" else "sell",
                        int(body["ord_qty"]), int(body["ord_uv"]), fee_bps=10, tax_bps=20,
                        outcome={"reject": "rejected", "unknown": "lost_partial"}.get(self.scenario, "normal"))
        else:
            old, = [o for o in s["orders"].values() if _id(o["order_id"]) == body["orig_ord_no"]
                    and o["symbol"] == body["stk_cd"] and o["remaining"]]
            if api == "kt10002" and int(body["mdfy_qty"]) == old["remaining"] and body["mdfy_cond_uv"] == "":
                book.amend(old["request_id"], key, int(body["mdfy_uv"]))
            elif api == "kt10003" and int(body["cncl_qty"]) == old["remaining"]:
                book.cancel(old["request_id"], key)
            else:
                raise ValueError
        events = book.advance(2)
        if not events:
            return None
        event, = events
        if event["kind"] == "rejected":
            return dict(return_code=9001), ""
        self.notices.append(_notice(event, event))
        reply = dict(return_code=0, ord_no=_id(event["order_id"]))
        if api in ("kt10000", "kt10001"):
            reply["dmst_stex_tp"] = "KRX"
        else:
            reply["base_orig_ord_no"] = _id(s["events"][0]["order_id"])
            field = "mdfy_qty" if api == "kt10002" else "cncl_qty"
            reply[field] = body[field]
        return reply, ""

    def fill(self, qty=1, *, duplicate=False):
        order, = [o for o in self.broker.state["orders"].values() if o["remaining"]]
        self.broker.schedule_fill(order["request_id"], qty, duplicate=duplicate)
        for event in self.broker.advance():
            self.notices.append(_notice(event, order))

    def page(self, api, body, key):
        s = self.broker.state
        balances = self.broker._balances()
        if api == "kt00001" and body == dict(qry_tp="2") and not key:
            return dict(return_code=0, entr=str(s["cash"]), ord_alow_amt=str(balances["available"])), ""
        if api == "ka10075" and body == dict(all_stk_tp="0", trde_tp="0", stk_cd="", stex_tp="1"):
            field = "oso"
            rows = [dict(ord_no=_id(o["order_id"]), stk_cd=o["symbol"], ord_qty=str(o["qty"]),
                         ord_pric=str(o["price"]), oso_qty=str(o["remaining"]), stex_tp="1",
                         io_tp_nm="+매수" if o["action"] == "buy" else "-매도")
                    for o in balances["open_orders"]]
        elif api == "kt00009" and body == dict(ord_dt="20261218", stk_bond_tp="1", mrkt_tp="0",
                                               sell_tp="0", qry_tp="0", stk_cd="", fr_ord_no="",
                                               dmst_stex_tp="KRX"):
            field = "acnt_ord_cntr_prst_array"
            rows = [_activity(e, s["orders"][e["request_id"]] if e["kind"] == "fill" else e)
                    for e in s["events"] if e["kind"] != "rejected"]
        elif api == "kt00018" and body == dict(qry_tp="1", dmst_stex_tp="KRX"):
            field = "acnt_evlt_remn_indv_tot"
            rows = [dict(stk_cd="A" + k, rmnd_qty=str(q), trde_able_qty=str(balances["sellable"][k]))
                    for k, q in balances["positions"].items() if q]
        else:
            raise ValueError
        start = int(key or 0)
        stop = start + 2
        return dict(return_code=0, **{field: rows[start:stop]}), str(stop) if stop < len(rows) else ""
