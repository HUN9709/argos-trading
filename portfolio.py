"""ARGOS local paper account. All amounts are integer KRW, quantities are shares."""
from datetime import datetime, timedelta, timezone
import re
import sqlite3


KST = timezone(timedelta(hours=9))
MAX_INTEGER = 2**53 - 1  # Round-trip through the browser without loss.
APPLICATION_ID = 0x41524753  # ARGS

SCHEMA = (
    """CREATE TABLE account (
        id INTEGER PRIMARY KEY CHECK(id = 1), initial_cash INTEGER NOT NULL,
        cash INTEGER NOT NULL CHECK(cash >= 0), realized INTEGER NOT NULL DEFAULT 0,
        fees INTEGER NOT NULL DEFAULT 0, version INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TABLE positions (
        symbol TEXT PRIMARY KEY, held INTEGER NOT NULL CHECK(held >= 0),
        cost INTEGER NOT NULL CHECK(cost >= 0))""",
    """CREATE TABLE orders (
        request_id TEXT PRIMARY KEY, symbol TEXT NOT NULL,
        action TEXT NOT NULL CHECK(action IN ('buy', 'sell')),
        qty INTEGER NOT NULL CHECK(qty > 0), price INTEGER NOT NULL CHECK(price > 0),
        remaining INTEGER NOT NULL CHECK(remaining BETWEEN 0 AND qty),
        instant_fee INTEGER, created_at TEXT NOT NULL, cancelled_at TEXT)""",
    """CREATE INDEX pending ON orders(symbol)
       WHERE remaining > 0 AND cancelled_at IS NULL""",
    """CREATE TABLE fills (
        id INTEGER PRIMARY KEY, request_id TEXT NOT NULL REFERENCES orders(request_id),
        fill_id TEXT NOT NULL, qty INTEGER NOT NULL CHECK(qty > 0),
        price INTEGER NOT NULL CHECK(price > 0), fee INTEGER NOT NULL CHECK(fee >= 0),
        held INTEGER NOT NULL, cash_after INTEGER NOT NULL, timestamp TEXT NOT NULL,
        UNIQUE(request_id, fill_id))""",
)


def _amount(n, minimum=0):
    if type(n) is not int or not minimum <= n <= MAX_INTEGER:
        raise ValueError("금액과 수량은 허용 범위의 정수여야 합니다.")
    return n


def _identifier(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 128:
        raise ValueError("주문 또는 체결 식별자를 확인하세요.")


class Portfolio:
    """One account per database. Each thread uses its own connection."""

    def __init__(self, path, initial_cash=10_000_000, *, clock=None):
        _amount(initial_cash)
        self.clock = clock or (lambda: datetime.now(KST))
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        try:
            self.db.execute("PRAGMA foreign_keys = ON")
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                app = self.db.execute("PRAGMA application_id").fetchone()[0]
                version = self.db.execute("PRAGMA user_version").fetchone()[0]
                if not app and not version and not self.db.execute(
                        "SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
                    for statement in SCHEMA:
                        self.db.execute(statement)
                    self.db.execute("INSERT INTO account(id, initial_cash, cash) VALUES(1, ?, ?)",
                                    (initial_cash, initial_cash))
                    self.db.execute(f"PRAGMA application_id = {APPLICATION_ID}")
                    self.db.execute("PRAGMA user_version = 1")
                elif (app, version) != (APPLICATION_ID, 1):
                    raise sqlite3.DatabaseError("지원하지 않는 모의 계좌 파일입니다.")
                self._balances()
        except BaseException:
            self.close()
            raise

    def close(self):
        self.db.close()

    def _timestamp(self):
        return self.clock().astimezone(KST).isoformat(timespec="milliseconds")

    def _balances(self):
        row = self.db.execute("SELECT * FROM account WHERE id = 1").fetchone()
        if not row:
            raise sqlite3.DatabaseError("계좌 정보가 없습니다.")
        state = dict(row)
        del state["id"]
        holdings, costs = {}, {}
        for symbol, held, cost in self.db.execute("SELECT symbol, held, cost FROM positions"):
            holdings[symbol], costs[symbol] = held, cost
        pending = [dict(o) for o in self.db.execute(
            """SELECT request_id, symbol, action, qty, remaining, price FROM orders
               WHERE remaining > 0 AND cancelled_at IS NULL ORDER BY rowid""")]
        sellable, reserved = holdings.copy(), 0
        for order in pending:
            symbol = order["symbol"]
            if order["action"] == "buy":
                reserved += order["remaining"] * order["price"]
            else:
                sellable[symbol] = sellable.get(symbol, 0) - order["remaining"]
        if (reserved > state["cash"] or any(q < 0 for q in sellable.values())
                or state["cash"] + sum(costs.values()) != state["initial_cash"] + state["realized"]):
            raise sqlite3.DatabaseError("모의 계좌의 현금·원가·예약 대조에 실패했습니다.")
        return dict(state, positions=holdings, cost_basis=costs, sellable=sellable,
                    available=state["cash"] - reserved, reserved=reserved, open_orders=pending)

    def _snapshot(self):
        state = self._balances()
        # The fills table is append-only. Read just the latest 50, oldest first.
        rows = self.db.execute(
            """SELECT f.id, f.request_id, f.fill_id, o.symbol, o.action, f.qty, f.price,
                      f.held, f.timestamp, f.fee, f.cash_after
               FROM fills f JOIN orders o USING(request_id) ORDER BY f.id DESC LIMIT 50""")
        receipts = [dict(row) for row in rows]
        return dict(state, receipts=receipts[::-1], count=receipts[0]["id"] if receipts else 0)

    def snapshot(self):
        with self.db:
            self.db.execute("BEGIN")
            return self._snapshot()

    def trade(self, symbol, action, qty, price, *, request_id, expected_version,
              allowed, cap=10, fee=0):
        """Reserve and fully execute a simulated order in a single commit."""
        return self._submit(symbol, action, qty, price, request_id, expected_version,
                            allowed, cap, _amount(fee))

    def reserve(self, symbol, action, qty, price, *, request_id, expected_version,
                allowed, cap=10):
        """Hold cash or shares until simulated fill or confirmed cancellation."""
        return self._submit(symbol, action, qty, price, request_id, expected_version,
                            allowed, cap, None)

    def _submit(self, symbol, action, qty, price, request_id, expected_version,
                allowed, cap, instant_fee):
        if not isinstance(symbol, str) or not re.fullmatch(r"[0-9]{6}", symbol):
            raise ValueError("6자리 종목 코드를 확인하세요.")
        if action not in ("buy", "sell"):
            raise ValueError("매수 또는 매도만 가능합니다.")
        _identifier(request_id)
        _amount(_amount(qty, 1) * _amount(price, 1))
        _amount(expected_version)
        _amount(cap)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            prior = self.db.execute(
                "SELECT symbol, action, qty, price, instant_fee FROM orders WHERE request_id = ?",
                (request_id,)).fetchone()
            if prior:
                if tuple(prior) != (symbol, action, qty, price, instant_fee):
                    raise ValueError("동일한 주문 ID에 서로 다른 요청이 들어왔습니다.")
                return self._snapshot()
            state = self._balances()
            if expected_version != state["version"]:
                raise ValueError("계좌가 변경됐습니다. 최신 잔고를 확인하세요.")
            pending = [o for o in state["open_orders"] if o["symbol"] == symbol]
            if any(o["action"] != action for o in pending):
                raise ValueError("반대 주문의 취소 또는 체결을 먼저 확인하세요.")
            if action == "buy":
                exposure = state["positions"].get(symbol, 0) + sum(o["remaining"] for o in pending)
                if exposure + qty > cap:
                    raise ValueError(f"종목별 보유 한도는 {cap}주입니다.")
                if qty * price + (instant_fee or 0) > state["available"]:
                    raise ValueError("주문 가능한 현금이 부족합니다.")
            elif qty > state["sellable"].get(symbol, 0):
                raise ValueError("매도 가능한 수량이 부족합니다.")
            self.db.execute(
                """INSERT INTO orders(request_id, symbol, action, qty, price, remaining,
                   instant_fee, created_at) VALUES(?,?,?,?,?,?,?,?)""",
                (request_id, symbol, action, qty, price, qty, instant_fee, self._timestamp()))
            if instant_fee is not None:
                self._record_fill(request_id, qty, price, "instant", instant_fee)
            result = self._advance()
            # Last gate inside the write lock. An exception rolls back the whole order.
            if not callable(allowed) or allowed() is not True:
                raise ValueError("모의 주문 허가가 만료되거나 중지됐습니다.")
            return result

    def _advance(self):
        self.db.execute("UPDATE account SET version = version + 1 WHERE id = 1")
        return self._snapshot()

    def _order(self, request_id):
        order = self.db.execute("SELECT * FROM orders WHERE request_id = ?", (request_id,)).fetchone()
        if not order:
            raise ValueError("등록된 주문이 없습니다.")
        return order

    def cancel(self, request_id):
        """Apply a confirmed cancellation, releasing only the outstanding balance."""
        _identifier(request_id)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            order = self._order(request_id)
            if order["cancelled_at"]:
                return self._snapshot()
            if not order["remaining"]:
                raise ValueError("이미 체결된 주문입니다.")
            self.db.execute("UPDATE orders SET cancelled_at = ? WHERE request_id = ?",
                            (self._timestamp(), request_id))
            return self._advance()

    def fill(self, request_id, qty, price, *, fill_id, fee=0):
        """Apply one incremental fill, identified uniquely within the order."""
        _identifier(request_id)
        _identifier(fill_id)
        _amount(_amount(qty, 1) * _amount(price, 1))
        _amount(fee)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            prior = self.db.execute(
                "SELECT qty, price, fee FROM fills WHERE request_id = ? AND fill_id = ?",
                (request_id, fill_id)).fetchone()
            if prior:
                if tuple(prior) != (qty, price, fee):
                    raise ValueError("동일한 체결 ID에 서로 다른 결과가 들어왔습니다.")
                return self._snapshot()
            self._record_fill(request_id, qty, price, fill_id, fee)
            return self._advance()

    def _record_fill(self, request_id, qty, price, fill_id, fee):
        order = self._order(request_id)
        if order["cancelled_at"] or qty > order["remaining"]:
            raise ValueError("남아 있는 주문 수량을 확인하세요.")
        buying = order["action"] == "buy"
        if (buying and price > order["price"]) or (not buying and price < order["price"]):
            raise ValueError("체결가가 지정가 조건에 어긋납니다.")
        state = self._balances()
        symbol = order["symbol"]
        held = state["positions"].get(symbol, 0)
        cost = state["cost_basis"].get(symbol, 0)
        value = qty * price
        if buying:
            delta = -value - fee
            held += qty
            cost -= delta
            profit = 0
        else:
            delta = value - fee
            # Round down the allocated cost, retaining the remainder until the last share.
            allocated = cost * qty // held
            held -= qty
            cost -= allocated
            profit = delta - allocated
        cash = state["cash"] + delta
        still_reserved = state["reserved"] - (qty * order["price"] if buying else 0)
        if cash < still_reserved:
            raise ValueError("수수료를 포함한 체결액이 주문 가능액을 초과합니다.")
        self.db.execute("UPDATE account SET cash=?, realized=?, fees=? WHERE id=1",
                        (_amount(cash), _amount(state["realized"] + profit, -MAX_INTEGER),
                         _amount(state["fees"] + fee)))
        self.db.execute(
            """INSERT INTO positions(symbol, held, cost) VALUES(?,?,?)
               ON CONFLICT(symbol) DO UPDATE SET held=excluded.held, cost=excluded.cost""",
            (symbol, held, _amount(cost)))
        self.db.execute("UPDATE orders SET remaining = remaining - ? WHERE request_id = ?",
                        (qty, request_id))
        self.db.execute(
            """INSERT INTO fills(request_id, fill_id, qty, price, fee, held, cash_after, timestamp)
               VALUES(?,?,?,?,?,?,?,?)""",
            (request_id, fill_id, qty, price, fee, held, cash, self._timestamp()))
