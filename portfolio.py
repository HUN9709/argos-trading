"""ARGOS local paper account. All amounts are integer KRW, quantities are shares."""
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import re
import sqlite3
import uuid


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

# Also used by a fresh database, so v1 upgrades and first-run setup follow the
# same path. Each DDL statement runs under the caller's BEGIN IMMEDIATE.
UPGRADE = (
    "ALTER TABLE account ADD COLUMN account_id TEXT",
    "ALTER TABLE account ADD COLUMN day TEXT",
    "ALTER TABLE account ADD COLUMN taxes INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE account ADD COLUMN net_flow INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE orders ADD COLUMN day TEXT",
    "ALTER TABLE orders ADD COLUMN owner TEXT NOT NULL DEFAULT 'strategy'",
    "ALTER TABLE orders ADD COLUMN fee_bps INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE orders ADD COLUMN tax_bps INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE orders ADD COLUMN instant_tax INTEGER",
    "ALTER TABLE orders ADD COLUMN unknown INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE orders ADD COLUMN confirmed_at TEXT",
    "ALTER TABLE orders ADD COLUMN cancel_requested_at TEXT",
    "ALTER TABLE fills ADD COLUMN day TEXT",
    "ALTER TABLE fills ADD COLUMN settle_day TEXT",
    "ALTER TABLE fills ADD COLUMN tax INTEGER NOT NULL DEFAULT 0",
    "CREATE INDEX settlement_date ON fills(settle_day)",
    "CREATE INDEX trade_date ON fills(day)",
    """CREATE TABLE movements (
        request_id TEXT PRIMARY KEY, day TEXT NOT NULL, timestamp TEXT NOT NULL,
        amount INTEGER NOT NULL CHECK(amount != 0), cash_after INTEGER NOT NULL)""",
    "CREATE INDEX flow_date ON movements(day)",
    """CREATE TABLE daily (
        day TEXT PRIMARY KEY, equity INTEGER NOT NULL, net_flow INTEGER NOT NULL,
        profit INTEGER NOT NULL, fees INTEGER NOT NULL, taxes INTEGER NOT NULL)""",
    """CREATE VIEW paper_orders AS
       SELECT request_id, day, symbol, action, qty, price, remaining, owner, fee_bps, tax_bps,
              CASE WHEN cancelled_at IS NOT NULL THEN 'CANCELLED'
                   WHEN remaining = 0 THEN 'FILLED'
                   WHEN unknown AND confirmed_at IS NULL THEN 'UNKNOWN'
                   WHEN cancel_requested_at IS NOT NULL THEN 'CANCELLING'
                   ELSE 'OPEN' END AS status
       FROM orders""",
)


def _weekdays(day, n=1):
    """Local simulation calendar, skipping weekends only."""
    current = date.fromisoformat(day)
    while n:
        current += timedelta(days=1)
        if current.weekday() < 5:
            n -= 1
    return current.isoformat()


def _cost(value, bps, explicit=None):
    charge = value * bps // 10_000
    if explicit is None:
        return charge
    if bps and explicit != charge:
        raise ValueError("체결 비용과 주문 시 지정한 요율이 다릅니다.")
    return _amount(explicit)


def _buy_hold(qty, price, fee_bps):
    gross = qty * price
    return gross + _cost(gross, fee_bps)


def _check_version(state, expected_version):
    if expected_version is not None and _amount(expected_version) != state["version"]:
        raise ValueError("계좌가 변경됐습니다. 최신 잔고를 확인하세요.")


def _valuation(state, prices):
    if not isinstance(prices, dict):
        raise ValueError("종목별 평가 가격을 확인하세요.")
    market = 0
    for symbol, qty in state["positions"].items():
        if qty:
            if symbol not in prices:
                raise ValueError("보유 종목의 평가 가격이 없습니다.")
            market += _amount(prices[symbol], 1) * qty
    equity = _amount(state["cash"] + market)
    return dict(equity=equity, profit=equity - state["initial_cash"] - state["net_flow"],
                daily_profit=equity - state["previous_close"] - state["daily_flow"])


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
        self.before_commit = None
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
                    version = 1
                elif app != APPLICATION_ID or version not in (1, 2):
                    raise sqlite3.DatabaseError("지원하지 않는 모의 계좌 파일입니다.")
                if version == 1:
                    self._upgrade()
                    self.db.execute("PRAGMA user_version = 2")
                self._balances()
        except BaseException:
            self.close()
            raise

    def close(self):
        self.db.close()

    @contextmanager
    def transaction(self, *, write=True):
        """Keep a gateway event and its ledger changes in one SQLite commit."""
        if not self.db.in_transaction:
            with self.db:
                self.db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield self.db
        elif not write:
            yield self.db
        else:
            # A failed command may be caught and logged by the outer transaction.
            # Roll back its writes without committing or discarding other events.
            self.db.execute("SAVEPOINT portfolio_command")
            try:
                yield self.db
            except BaseException:
                # SQLite can abort the entire transaction on an I/O error.
                if self.db.in_transaction:
                    self.db.execute("ROLLBACK TO portfolio_command")
                raise
            finally:
                if self.db.in_transaction:
                    self.db.execute("RELEASE portfolio_command")

    def _timestamp(self):
        return self.clock().astimezone(KST).isoformat(timespec="milliseconds")

    def _upgrade(self):
        """Retain all v1 rows. Reconstruct historic closes using last known fills."""
        source = self.db.execute("SELECT initial_cash FROM account WHERE id=1").fetchone()
        if not source or self.db.execute("PRAGMA foreign_key_check").fetchone():
            raise sqlite3.DatabaseError("기존 모의 계좌를 대조할 수 없습니다.")
        for statement in UPGRADE:
            self.db.execute(statement)
        self.db.execute("UPDATE orders SET day=substr(created_at,1,10)")
        self.db.execute("UPDATE orders SET instant_tax=0 WHERE instant_fee IS NOT NULL")
        old = self.db.execute(
            """SELECT f.id, f.timestamp, o.symbol, f.price, f.held, f.cash_after, f.fee
               FROM fills f JOIN orders o USING(request_id) ORDER BY f.id""").fetchall()
        today = self._timestamp()[:10]
        day = old[0]["timestamp"][:10] if old else today
        cash = previous = source["initial_cash"]
        fees, market = 0, {}

        def close_before(target):
            nonlocal day, previous, fees
            if target < day:
                raise sqlite3.DatabaseError("기존 계좌의 체결 시각 순서가 잘못되었습니다.")
            while day < target:
                equity = cash + sum(market.values())
                self.db.execute("INSERT INTO daily VALUES (?, ?, 0, ?, ?, 0)",
                                (day, equity, equity - previous, fees))
                previous, fees, day = equity, 0, min(_weekdays(day), target)

        for fill in old:
            close_before(fill["timestamp"][:10])
            self.db.execute("UPDATE fills SET day=?, settle_day=? WHERE id=?",
                            (day, _weekdays(day, 2), fill["id"]))
            cash = fill["cash_after"]
            market[fill["symbol"]] = fill["held"] * fill["price"]
            fees += fill["fee"]
        close_before(max(day, today))
        self.db.execute("UPDATE account SET account_id=?, day=? WHERE id=1",
                        (uuid.uuid4().hex, day))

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
            """SELECT p.* FROM orders o JOIN paper_orders p USING(request_id)
               WHERE o.remaining > 0 AND o.cancelled_at IS NULL ORDER BY o.rowid""")]
        sellable, reserved = holdings.copy(), 0
        for order in pending:
            symbol = order["symbol"]
            if order["action"] == "buy":
                reserved += _buy_hold(order["remaining"], order["price"], order["fee_bps"])
            else:
                sellable[symbol] = sellable.get(symbol, 0) - order["remaining"]
        if (reserved > state["cash"] or any(q < 0 for q in sellable.values())
                or not state["account_id"] or not state["day"]
                or state["cash"] + sum(costs.values())
                != state["initial_cash"] + state["realized"] + state["net_flow"]):
            raise sqlite3.DatabaseError("모의 계좌의 현금·원가·예약 대조에 실패했습니다.")
        day = state["day"]
        settlements = [dict(r) for r in self.db.execute(
            """SELECT f.settle_day AS day,
                      SUM(CASE WHEN o.action='buy' THEN f.qty*f.price+f.fee ELSE 0 END) AS buy,
                      SUM(CASE WHEN o.action='sell' THEN f.qty*f.price-f.fee-f.tax ELSE 0 END) AS sell
               FROM fills f JOIN orders o USING(request_id) WHERE f.settle_day>?
               GROUP BY f.settle_day ORDER BY f.settle_day""", (day,))]
        for row in settlements:
            row["net"] = row["sell"] - row["buy"]
        unsettled = sum(row["sell"] for row in settlements)
        daily_fees, daily_taxes = self.db.execute(
            "SELECT COALESCE(SUM(fee),0), COALESCE(SUM(tax),0) FROM fills WHERE day=?",
            (day,)).fetchone()
        daily_flow = self.db.execute(
            "SELECT COALESCE(SUM(amount),0) FROM movements WHERE day=?", (day,)).fetchone()[0]
        prior = self.db.execute("SELECT equity FROM daily ORDER BY day DESC LIMIT 1").fetchone()
        return dict(state, positions=holdings, cost_basis=costs, sellable=sellable,
                    daily_flow=daily_flow, daily_fees=daily_fees, daily_taxes=daily_taxes,
                    previous_close=prior[0] if prior else state["initial_cash"],
                    settlements=settlements, unsettled=unsettled,
                    withdrawable=max(0, state["cash"] - reserved - max(0, unsettled)),
                    available=state["cash"] - reserved, reserved=reserved, open_orders=pending)

    def _snapshot(self):
        state = self._balances()
        # The fills table is append-only. Read just the latest 50, oldest first.
        rows = self.db.execute(
            """SELECT f.id, f.request_id, f.fill_id, o.symbol, o.action, f.qty, f.price,
                      f.held, f.timestamp, f.fee, f.cash_after, f.day, f.tax, f.settle_day, o.owner
               FROM fills f JOIN orders o USING(request_id) ORDER BY f.id DESC LIMIT 50""")
        receipts = [dict(row) for row in rows]
        daily = self.db.execute("SELECT * FROM daily ORDER BY day DESC LIMIT 50").fetchall()
        moves = self.db.execute("SELECT * FROM movements ORDER BY rowid DESC LIMIT 50").fetchall()
        return dict(state, receipts=receipts[::-1], count=receipts[0]["id"] if receipts else 0,
                    movements=[dict(m) for m in reversed(moves)], daily=[dict(d) for d in reversed(daily)])

    def snapshot(self, prices=None):
        with self.transaction(write=False):
            result = self._snapshot()
            if prices is not None:
                result.update(_valuation(result, prices))
            return result

    def _has_replacements(self):
        # Pre-gateway accounts and serialized replay baselines have no link table.
        return self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='paper_replacements'"
        ).fetchone() is not None

    def statement(self, *, normalize_unknown=False):
        """Read every economic record in a single snapshot for independent reconciliation."""
        order_status = ("CASE WHEN status='UNKNOWN' THEN 'OPEN' ELSE status END"
                        if normalize_unknown else "status")
        queries = {
            "account": "SELECT initial_cash, cash, realized, fees, taxes, day, net_flow FROM account",
            "positions": "SELECT symbol, held, cost FROM positions ORDER BY symbol",
            "orders": f"""SELECT request_id, day, symbol, action, qty, price, remaining, owner,
                          fee_bps, tax_bps, {order_status} FROM paper_orders ORDER BY request_id""",
            "fills": """SELECT request_id, fill_id, qty, price, fee, tax, day, settle_day, held,
                        cash_after FROM fills ORDER BY request_id, fill_id""",
            "movements": "SELECT request_id, day, amount, cash_after FROM movements ORDER BY request_id",
            "daily": "SELECT day, equity, net_flow, profit, fees, taxes FROM daily ORDER BY day",
            # Pre-gateway ledgers cannot contain this terminal state, so their
            # existing statement bytes stay identical.
            "rejections": """SELECT request_id FROM orders WHERE unknown
                             AND confirmed_at IS NULL AND cancelled_at IS NOT NULL
                             ORDER BY request_id""",
        }
        digest = hashlib.sha256()
        counts = {}
        with self.transaction(write=False):
            version = self._balances()["version"]
            if self._has_replacements():
                queries["replacements"] = """SELECT request_id, replacement_id, requested_qty
                                             FROM paper_replacements ORDER BY request_id"""
            for name, query in queries.items():
                counts[name] = 0
                for row in self.db.execute(query):
                    digest.update(json.dumps([name, *row], separators=(",", ":")).encode())
                    counts[name] += 1
        return dict(digest=digest.hexdigest(), orders=counts["orders"], fills=counts["fills"],
                    movements=counts["movements"], version=version)

    def move_cash(self, amount, *, request_id, expected_version):
        """Positive for deposits, negative for withdrawals. No implicit P&L."""
        _identifier(request_id)
        _amount(expected_version)
        if not _amount(amount, -MAX_INTEGER):
            raise ValueError("입출금액은 0원일 수 없습니다.")
        with self.transaction():
            prior = self.db.execute("SELECT amount FROM movements WHERE request_id=?",
                                    (request_id,)).fetchone()
            if prior:
                if prior[0] != amount:
                    raise ValueError("같은 입출금 ID에 다른 금액을 사용할 수 없습니다.")
                return self._snapshot()
            if self.db.execute("SELECT 1 FROM orders WHERE request_id=?", (request_id,)).fetchone():
                raise ValueError("주문에 사용된 ID입니다.")
            state = self._balances()
            _check_version(state, expected_version)
            self._require_known(state)
            if -amount > state["withdrawable"]:
                raise ValueError("출금 가능액을 초과했습니다.")
            cash = _amount(state["cash"] + amount)
            net_flow = _amount(state["net_flow"] + amount, -MAX_INTEGER)
            self.db.execute("INSERT INTO movements VALUES(?,?,?,?,?)",
                            (request_id, state["day"], self._timestamp(), amount, cash))
            self.db.execute("UPDATE account SET cash=?, net_flow=? WHERE id=1", (cash, net_flow))
            return self._advance()

    def advance_day(self, prices, *, expected_version, to_day=None):
        """Mark current holdings, close and open the next simulated day atomically."""
        _amount(expected_version)
        if isinstance(to_day, date) and not isinstance(to_day, datetime):
            to_day = to_day.isoformat()
        if to_day is not None and (not isinstance(to_day, str)
                                   or date.fromisoformat(to_day).isoformat() != to_day):
            raise ValueError("날짜는 YYYY-MM-DD 형식이어야 합니다.")
        with self.transaction():
            state = self._balances()
            day = state["day"]
            if to_day == day:
                return self._snapshot()
            _check_version(state, expected_version)
            target = to_day if to_day is not None else _weekdays(day)
            if target < day:
                raise ValueError("이전 모의 거래일로 돌아갈 수 없습니다.")
            value = _valuation(state, prices)
            fields = (state["daily_flow"], value["daily_profit"],
                      state["daily_fees"], state["daily_taxes"])
            while day < target:
                self.db.execute("INSERT INTO daily VALUES (?,?,?,?,?,?)",
                                (day, value["equity"], *fields))
                # No intervening fills, marks or bank movements on skipped dates.
                fields = (0, 0, 0, 0)
                day = min(_weekdays(day), target)
            self.db.execute("UPDATE account SET day=? WHERE id=1", (day,))
            return self._advance()

    @staticmethod
    def _require_known(state):
        if any(o["status"] == "UNKNOWN" for o in state["open_orders"]):
            raise ValueError("접수 미확인 주문을 대조한 뒤 다시 시도하세요.")

    def trade(self, symbol, action, qty, price, *, request_id, expected_version,
              allowed, cap=10, fee=None, tax=None, fee_bps=0, tax_bps=0, owner="strategy"):
        """Reserve and fully execute a simulated order in a single commit."""
        return self._submit(symbol, action, qty, price, request_id, expected_version,
                            allowed, cap, fee_bps, tax_bps, owner, False, (fee, tax))

    def reserve(self, symbol, action, qty, price, *, request_id, expected_version,
                allowed, cap=10, fee_bps=0, tax_bps=0, owner="strategy", unknown=False):
        """Hold cash or shares until simulated fill or confirmed cancellation."""
        return self._submit(symbol, action, qty, price, request_id, expected_version,
                            allowed, cap, fee_bps, tax_bps, owner, unknown, None)

    def _submit(self, symbol, action, qty, price, request_id, expected_version,
                allowed, cap, fee_bps, tax_bps, owner, unknown, instant):
        if not isinstance(symbol, str) or not re.fullmatch(r"[0-9]{6}", symbol):
            raise ValueError("6자리 종목 코드를 확인하세요.")
        if action not in ("buy", "sell"):
            raise ValueError("매수 또는 매도만 가능합니다.")
        _identifier(request_id)
        value = _amount(_amount(qty, 1) * _amount(price, 1))
        _amount(expected_version)
        _amount(cap)
        if owner not in ("strategy", "external") or type(unknown) is not bool:
            raise ValueError("주문 소유자와 접수 상태를 확인하세요.")
        if _amount(fee_bps) + _amount(tax_bps) > 10_000:
            raise ValueError("수수료율과 세율 합계는 10,000bp 이하여야 합니다.")
        instant_fee = instant_tax = None
        if instant is not None:
            instant_fee, instant_tax = self._charges(action, value, fee_bps, tax_bps, *instant)
        with self.transaction():
            prior = self.db.execute(
                """SELECT symbol, action, qty, price, instant_fee, instant_tax, owner,
                          unknown, fee_bps, tax_bps FROM orders WHERE request_id = ?""",
                (request_id,)).fetchone()
            if prior:
                if tuple(prior) != (symbol, action, qty, price, instant_fee, instant_tax,
                                    owner, unknown, fee_bps, tax_bps):
                    raise ValueError("동일한 주문 ID에 서로 다른 요청이 들어왔습니다.")
                if self._has_replacements() and self.db.execute(
                        "SELECT 1 FROM paper_replacements WHERE replacement_id=?",
                        (request_id,)).fetchone():
                    raise ValueError("정정 주문에 사용된 ID입니다.")
                return self._snapshot()
            self._insert_order(request_id, symbol, action, qty, price, expected_version,
                               cap, fee_bps, tax_bps, owner, unknown, instant_fee, instant_tax)
            if instant_fee is not None:
                self._record_fill(self._order(request_id), qty, price, "instant", instant_fee, instant_tax)
            # Last gate inside the write lock. An exception rolls back the whole order.
            if not callable(allowed) or allowed() is not True:
                raise ValueError("모의 주문 허가가 만료되거나 중지됐습니다.")
            return self._advance()

    def _insert_order(self, request_id, symbol, action, qty, price, expected_version, cap,
                      fee_bps, tax_bps, owner, unknown=False, instant_fee=None, instant_tax=None):
        """Apply the same account limits to new and confirmed replacement orders."""
        if self.db.execute("SELECT 1 FROM movements WHERE request_id=?", (request_id,)).fetchone():
            raise ValueError("입출금에 사용된 ID입니다.")
        state = self._balances()
        _check_version(state, expected_version)
        self._require_known(state)
        pending = [o for o in state["open_orders"] if o["symbol"] == symbol]
        if any(o["owner"] == "external" or o["status"] == "CANCELLING" for o in pending):
            raise ValueError("외부 주문 또는 취소 대기 주문이 남아 있습니다.")
        if any(o["action"] != action for o in pending):
            raise ValueError("반대 주문의 취소 또는 체결을 먼저 확인하세요.")
        if action == "buy":
            exposure = state["positions"].get(symbol, 0) + sum(o["remaining"] for o in pending)
            if exposure + qty > cap:
                raise ValueError(f"종목별 보유 한도는 {cap}주입니다.")
            hold = _buy_hold(qty, price, fee_bps) if instant_fee is None else qty * price + instant_fee
            if hold > state["available"]:
                raise ValueError("주문 가능한 현금이 부족합니다.")
        elif qty > state["sellable"].get(symbol, 0):
            raise ValueError("매도 가능한 수량이 부족합니다.")
        self.db.execute(
            """INSERT INTO orders(request_id, symbol, action, qty, price, remaining,
               instant_fee, created_at, instant_tax, owner, unknown, fee_bps, tax_bps, day)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (request_id, symbol, action, qty, price, qty, instant_fee, self._timestamp(),
             instant_tax, owner, unknown, fee_bps, tax_bps, state["day"]))

    def _advance(self):
        self.db.execute("UPDATE account SET version = version + 1 WHERE id = 1")
        result = self._snapshot()
        if self.before_commit is not None:
            self.before_commit(result)
        return result

    def _order(self, request_id):
        order = self.db.execute("SELECT * FROM orders WHERE request_id = ?", (request_id,)).fetchone()
        if not order:
            raise ValueError("등록된 주문이 없습니다.")
        return order

    def confirm(self, request_id, *, verified=False, expected_version=None):
        """Clear an uncertain submission only after a successful statement match."""
        _identifier(request_id)
        if verified is not True:
            raise ValueError("독립 원장과 접수 결과 대조가 필요합니다.")
        with self.transaction():
            order = self._order(request_id)
            if not order["unknown"]:
                raise ValueError("접수 미확인 주문이 아닙니다.")
            if order["confirmed_at"]:
                return self._snapshot()
            if order["cancelled_at"]:
                raise ValueError("이미 미접수로 확인된 주문입니다.")
            _check_version(self._balances(), expected_version)
            self.db.execute("UPDATE orders SET confirmed_at=? WHERE request_id=?",
                            (self._timestamp(), request_id))
            return self._advance()

    def reject_unknown(self, request_id, *, verified=False, expected_version=None):
        """Release a submission hold only after a complete, negative broker lookup."""
        _identifier(request_id)
        if verified is not True:
            raise ValueError("전체 주문·체결 조회로 미접수를 확인해야 합니다.")
        with self.transaction():
            order = self._order(request_id)
            if (order["owner"] != "strategy" or not order["unknown"] or order["confirmed_at"]
                    or order["qty"] != order["remaining"]):
                raise ValueError("미접수로 확정할 수 없는 주문입니다.")
            if order["cancelled_at"]:
                return self._snapshot()
            _check_version(self._balances(), expected_version)
            # Keep the ID and the original reservation size as a terminal record.
            # A missing confirmation distinguishes this from an accepted cancellation.
            self.db.execute("UPDATE orders SET cancelled_at=? WHERE request_id=?",
                            (self._timestamp(), request_id))
            return self._advance()

    def replace(self, request_id, *, replacement_id, price, qty=None, verified=False,
                expected_version=None, cap=10):
        """Apply a confirmed amendment notification. This never sends an order."""
        _identifier(request_id)
        _identifier(replacement_id)
        _amount(price, 1)
        _amount(cap)
        if qty is not None:
            _amount(qty, 1)
        if verified is not True:
            raise ValueError("정정 접수와 원주문 연결을 확인해야 합니다.")
        with self.transaction():
            order = self._order(request_id)
            self.db.execute("""CREATE TABLE IF NOT EXISTS paper_replacements (
                request_id TEXT PRIMARY KEY REFERENCES orders(request_id),
                replacement_id TEXT NOT NULL UNIQUE REFERENCES orders(request_id),
                requested_qty INTEGER, CHECK(request_id != replacement_id))""")
            prior = self.db.execute(
                """SELECT r.request_id, o.price, r.requested_qty FROM orders o
                   LEFT JOIN paper_replacements r ON r.replacement_id=o.request_id
                   WHERE o.request_id=?""", (replacement_id,)).fetchone()
            if prior:
                if tuple(prior) != (request_id, price, qty):
                    raise ValueError("같은 정정 주문 ID에 다른 요청을 사용할 수 없습니다.")
                return self._snapshot()
            if (order["owner"] != "strategy" or order["cancelled_at"] or not order["remaining"]
                    or (order["unknown"] and not order["confirmed_at"])):
                raise ValueError("접수한 전략 주문의 미체결분만 정정할 수 있습니다.")
            if qty is not None and qty > order["qty"]:
                raise ValueError("원주문 수량을 초과해 정정할 수 없습니다.")
            # Fills received after the amendment request take precedence. Release
            # the old hold and recheck the new one inside the same write lock.
            remaining = order["remaining"] if qty is None else min(qty, order["remaining"])
            _amount(remaining * price)
            self.db.execute("UPDATE orders SET cancelled_at=? WHERE request_id=?",
                            (self._timestamp(), request_id))
            self._insert_order(replacement_id, order["symbol"], order["action"], remaining,
                               price, expected_version, cap, order["fee_bps"], order["tax_bps"],
                               order["owner"])
            self.db.execute("INSERT INTO paper_replacements VALUES (?,?,?)",
                            (request_id, replacement_id, qty))
            return self._advance()

    def request_cancel(self, request_id, *, expected_version=None):
        """Mark an order as cancelling. Late fills are still valid."""
        return self._cancel(request_id, expected_version, False)

    def cancel(self, request_id, *, expected_version=None):
        """Apply a confirmed cancellation, releasing only the outstanding balance."""
        return self._cancel(request_id, expected_version, True)

    def _cancel(self, request_id, expected_version, confirmed):
        _identifier(request_id)
        with self.transaction():
            order = self._order(request_id)
            if order["owner"] != "strategy":
                raise ValueError("외부 주문은 전략에서 취소할 수 없습니다.")
            if order["unknown"] and not order["confirmed_at"]:
                raise ValueError("접수 결과를 먼저 확인하세요.")
            if order["cancelled_at"] or (not confirmed and order["cancel_requested_at"]):
                return self._snapshot()
            if not order["remaining"]:
                raise ValueError("이미 체결된 주문입니다.")
            _check_version(self._balances(), expected_version)
            column = "cancelled_at" if confirmed else "cancel_requested_at"
            self.db.execute(f"UPDATE orders SET {column} = ? WHERE request_id = ?",
                            (self._timestamp(), request_id))
            return self._advance()

    @staticmethod
    def _charges(action, value, fee_bps, tax_bps, fee, tax):
        fee = _cost(value, fee_bps, fee)
        tax = _cost(value, tax_bps if action == "sell" else 0, tax)
        if action == "buy" and tax:
            raise ValueError("모의 거래세는 매도에만 적용합니다.")
        if action == "sell" and fee + tax > value:
            raise ValueError("체결 비용이 매도 금액을 넘을 수 없습니다.")
        return fee, tax

    def fill(self, request_id, qty, price, *, fill_id, fee=None, tax=None, expected_version=None):
        """Apply one incremental fill, identified uniquely within the order."""
        _identifier(request_id)
        _identifier(fill_id)
        value = _amount(_amount(qty, 1) * _amount(price, 1))
        with self.transaction():
            order = self._order(request_id)
            fee, tax = self._charges(order["action"], value, order["fee_bps"], order["tax_bps"],
                                     fee, tax)
            prior = self.db.execute(
                "SELECT qty, price, fee, tax FROM fills WHERE request_id = ? AND fill_id = ?",
                (request_id, fill_id)).fetchone()
            if prior:
                if tuple(prior) != (qty, price, fee, tax):
                    raise ValueError("동일한 체결 ID에 서로 다른 결과가 들어왔습니다.")
                return self._snapshot()
            _check_version(self._balances(), expected_version)
            self._record_fill(order, qty, price, fill_id, fee, tax)
            return self._advance()

    def _record_fill(self, order, qty, price, fill_id, fee, tax):
        request_id = order["request_id"]
        if order["unknown"] and not order["confirmed_at"]:
            raise ValueError("접수 미확인 주문을 대조하기 전에는 체결할 수 없습니다.")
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
            delta = value - fee - tax
            # Round down the allocated cost, retaining the remainder until the last share.
            allocated = cost * qty // held
            held -= qty
            cost -= allocated
            profit = delta - allocated
        cash = state["cash"] + delta
        still_reserved = state["reserved"]
        if buying:
            # Reprice the unfilled part so floor rounding never releases another order's cash.
            still_reserved -= _buy_hold(order["remaining"], order["price"], order["fee_bps"])
            still_reserved += _buy_hold(order["remaining"] - qty, order["price"], order["fee_bps"])
        if cash < still_reserved:
            raise ValueError("수수료를 포함한 체결액이 주문 가능액을 초과합니다.")
        self.db.execute("UPDATE account SET cash=?, realized=?, fees=?, taxes=? WHERE id=1",
                        (_amount(cash), _amount(state["realized"] + profit, -MAX_INTEGER),
                         _amount(state["fees"] + fee), _amount(state["taxes"] + tax)))
        self.db.execute(
            """INSERT INTO positions(symbol, held, cost) VALUES(?,?,?)
               ON CONFLICT(symbol) DO UPDATE SET held=excluded.held, cost=excluded.cost""",
            (symbol, held, _amount(cost)))
        self.db.execute("UPDATE orders SET remaining = remaining - ? WHERE request_id = ?",
                        (qty, request_id))
        self.db.execute(
            """INSERT INTO fills(request_id, fill_id, qty, price, fee, held, cash_after, timestamp,
                                 day, settle_day, tax) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (request_id, fill_id, qty, price, fee, held, cash, self._timestamp(), state["day"],
             _weekdays(state["day"], 2), tax))
