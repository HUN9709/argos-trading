"""Asynchronous trading adapter and deterministic, in-process paper exchange.

The server owns a separate account. It never reads Portfolio, accesses the
network or sleeps. Only advance() moves its clock and delivers messages.
"""
from copy import deepcopy
import re
from typing import Protocol


class BrokerUnavailable(RuntimeError):
    """The adapter cannot send this command or query."""


class BrokerAdapter(Protocol):
    """Sending is not acceptance. Consume notifications and queries separately."""

    def submit(self, request_id, symbol, action, qty, price, *, fee_bps=0, tax_bps=0): ...
    def amend(self, request_id, command_id, price): ...
    def cancel(self, request_id, command_id): ...
    def query(self) -> str: ...
    def health(self) -> dict: ...
    def poll(self) -> list[dict]: ...


def _number(n, minimum=0):
    if type(n) is not int or not minimum <= n <= 2**53 - 1:
        raise ValueError("정수 범위를 확인하세요.")
    return n


def _id(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 128:
        raise ValueError("요청 식별자를 확인하세요.")
    return value


def _hold(order):
    value = order["remaining"] * order["price"]
    return value + value * order["fee_bps"] // 10_000


class MockBroker:
    """One single-writer test account. Persist state as JSON between steps."""

    def __init__(self, initial_cash=10_000_000, state=None):
        if state is None:
            state = dict(now=0, fault=None, last_ok=0, queries=0, pending=[],
                         commands={}, processed=[], events=[], orders={}, positions={},
                         last_fill=None,
                         cash=_number(initial_cash), fees=0, taxes=0)
        self.state = state

    def health(self):
        s = self.state
        return dict(now=s["now"], fault=s["fault"], last_ok=s["last_ok"],
                    connected=s["fault"] != "offline", authenticated=s["fault"] != "expired",
                    can_duplicate=s["last_fill"] is not None,
                    sent=len(s["commands"]), queries=s["queries"])

    def set_fault(self, fault):
        if fault not in (None, "offline", "expired", "limited", "slow", "incomplete"):
            raise ValueError("지원하지 않는 모의 장애입니다.")
        self.state["fault"] = fault

    def _schedule(self, kind, delay, **data):
        due = _number(self.state["now"] + _number(delay))
        self.state["pending"].append(dict(due=due, kind=kind, **data))
        # Stable for events due in the same virtual second, including after restart.
        self.state["pending"].sort(key=lambda task: task["due"])

    def _check(self, *, query=False):
        fault = self.state["fault"]
        if fault is not None and not (query and fault in ("slow", "incomplete")):
            raise BrokerUnavailable(fault)

    def _send(self, op, request_id, command_id, delay, **details):
        self._check()
        s = self.state
        if _id(command_id) in s["commands"]:
            raise ValueError("이미 전송한 명령입니다.")
        command = dict(op=op, request_id=_id(request_id), command_id=command_id,
                       sent_at=s["now"], **details)
        if op != "submit":
            order = s["orders"].get(request_id)
            if not order or not order["remaining"]:
                raise ValueError("정정·취소 가능한 주문이 없습니다.")
            command["original_order_id"] = order["order_id"]
        self._schedule("command", delay, command_id=command_id)
        s["commands"][command_id] = command

    def submit(self, request_id, symbol, action, qty, price, *, fee_bps=0, tax_bps=0,
               outcome="normal", delay=1):
        if (not isinstance(symbol, str) or not re.fullmatch(r"[0-9]{6}", symbol)
                or action not in ("buy", "sell")):
            raise ValueError("종목 코드와 주문 방향을 확인하세요.")
        _number(_number(qty, 1) * _number(price, 1))
        if _number(fee_bps) + _number(tax_bps) > 10_000:
            raise ValueError("수수료율과 세율을 확인하세요.")
        if outcome not in ("normal", "rejected", "lost_absent", "lost_open", "lost_partial"):
            raise ValueError("접수 응답 종류를 확인하세요.")
        if outcome == "lost_partial" and qty < 2:
            raise ValueError("부분 체결은 2주 이상 주문하세요.")
        self._send("submit", request_id, request_id, delay, symbol=symbol, action=action,
                   qty=qty, price=price, fee_bps=fee_bps, tax_bps=tax_bps, outcome=outcome)

    def amend(self, request_id, command_id, price, *, delay=2):
        self._send("amend", request_id, command_id, delay, price=_number(price, 1))

    def cancel(self, request_id, command_id, *, delay=2):
        self._send("cancel", request_id, command_id, delay)

    def schedule_fill(self, request_id, qty, price=None, *, delay=1, duplicate=False):
        """Inject an exchange match, even while the client is disconnected."""
        if self.state["commands"].get(_id(request_id), {}).get("op") not in ("submit", "amend"):
            raise ValueError("원주문을 확인하세요.")
        if type(duplicate) is not bool:
            raise ValueError("중복 통지 설정을 확인하세요.")
        self._schedule("fill", delay, request_id=request_id, qty=_number(qty, 1),
                       price=None if price is None else _number(price, 1), duplicate=duplicate)

    def duplicate(self):
        """Replay the last observed fill. Never disclose an unobserved server fill."""
        last = self.state["last_fill"]
        if last is None:
            raise ValueError("수신한 체결이 없습니다.")
        return self.state["events"][last - 1].copy()

    def query(self, *, delay=1, complete=True):
        self._check(query=True)
        if type(complete) is not bool:
            raise ValueError("조회 범위를 확인하세요.")
        s = self.state
        query_id = f"Q{s['queries'] + 1}"
        extra = 10 if s["fault"] == "slow" else 0
        self._schedule("account", _number(delay) + extra, query_id=query_id,
                       complete=complete and s["fault"] != "incomplete",
                       quote_at=s["now"] if extra else None)
        s["queries"] += 1
        return query_id

    def _balances(self):
        s = self.state
        orders = [o for _, o in sorted(s["orders"].items()) if o["remaining"]]
        sellable = s["positions"].copy()
        reserved = 0
        for order in orders:
            if order["action"] == "buy":
                reserved += _hold(order)
            else:
                sellable[order["symbol"]] -= order["remaining"]
        return dict(cash=s["cash"], available=s["cash"] - reserved, reserved=reserved,
                    fees=s["fees"], taxes=s["taxes"], positions=s["positions"].copy(),
                    sellable=sellable, open_orders=[order.copy() for order in orders])

    def _account(self, task):
        s = self.state
        pending = [t["command_id"] for t in s["pending"] if t["kind"] == "command"]
        all_pages = task["complete"] and s["fault"] != "incomplete"
        events = s["events"] if all_pages else s["events"][:-1]
        complete = all_pages and not pending
        processed = s["processed"].copy() if complete else []
        absent = [key for key in processed if s["commands"][key].get("outcome") == "lost_absent"]
        return dict(kind="account", at=s["now"], query_id=task["query_id"],
                    seq=len(s["events"]), complete=complete,
                    quotes={"005930": 90_000, "000660": 200_000},
                    quote_at=s["now"] if task["quote_at"] is None else task["quote_at"],
                    processed=processed, absent=absent,
                    events=deepcopy(events), in_flight=pending, **self._balances())

    def _record(self, kind, order, **details):
        s = self.state
        event = dict(order, **details)
        event.update(kind=kind, at=s["now"], seq=len(s["events"]) + 1)
        s["events"].append(event)
        return event.copy()

    def _receive(self, command):
        """Exchange-side resolution against balances *at receipt*, after racing fills."""
        s = self.state
        request_id, op = command["request_id"], command["op"]
        s["processed"].append(command["command_id"])
        outcome = command.get("outcome", "normal")
        if outcome == "lost_absent":
            return []
        balances = self._balances()
        available = balances["available"]
        reason = "mock_rejection" if outcome == "rejected" else None
        if op == "submit":
            order = {k: command[k] for k in ("request_id", "symbol", "action", "price",
                                              "qty", "fee_bps", "tax_bps")}
            order.update(remaining=order["qty"], cumulative_qty=0)
            if (order["action"] == "sell"
                    and order["qty"] > balances["sellable"].get(order["symbol"], 0)):
                reason = "insufficient_shares"
            kind = "accepted"
        else:
            order = s["orders"][request_id].copy()
            if not order["remaining"] or order["order_id"] != command["original_order_id"]:
                reason = "no_longer_open"
            if op == "amend":
                available += _hold(order)
                order.update(price=command["price"], qty=order["remaining"], cumulative_qty=0)
                kind = "amended"
            else:
                kind = "cancelled"
        order.update(op=op, command_id=command["command_id"],
                     original_order_id=command.get("original_order_id"),
                     order_id=f"O{len(s['events']) + 1}")
        if not reason and op != "cancel" and order["action"] == "buy" and _hold(order) > available:
            reason = "insufficient_cash"
        if reason:
            event = self._record("rejected", order, reason=reason,
                                 remaining=s["orders"].get(request_id, {}).get("remaining", 0))
        else:
            if op != "submit":
                old = s["orders"][request_id]
                old.update(cancelled_qty=old["remaining"], remaining=0)
                if op == "cancel":
                    order.update(cancelled_qty=order["remaining"], remaining=0)
            if op != "cancel":
                new_id = command["command_id"]
                s["orders"][new_id] = dict(order, request_id=new_id)
            event = self._record(kind, order)
            if outcome == "lost_partial":
                self._fill(request_id, 1, None)
        return [event] if outcome in ("normal", "rejected") else []

    def _fill(self, request_id, qty, price):
        s = self.state
        order = s["orders"].get(request_id)
        if not order or not order["remaining"]:
            return []
        buying = order["action"] == "buy"
        limit = order["price"]
        if price is None:
            price = limit
        if (buying and price > limit) or (not buying and price < limit):
            return []
        qty = min(qty, order["remaining"])
        value = qty * price
        fee = value * order["fee_bps"] // 10_000
        tax = 0 if buying else value * order["tax_bps"] // 10_000
        s["cash"] += (-value if buying else value) - fee - tax
        s["fees"] += fee
        s["taxes"] += tax
        symbol = order["symbol"]
        held = s["positions"].get(symbol, 0) + (qty if buying else -qty)
        s["positions"][symbol] = held
        order["remaining"] -= qty
        order["cumulative_qty"] += qty
        return [self._record("fill", order, fill_id=f"F{len(s['events']) + 1}", qty=qty,
                             price=price, fee=fee, tax=tax, held=held, cash_after=s["cash"])]

    def poll(self):
        return self.advance(0)

    def advance(self, seconds=1):
        """Run due server tasks, losing only delivery during a disconnection."""
        s = self.state
        target = _number(s["now"] + _number(seconds))
        delivered = []
        while s["pending"] and s["pending"][0]["due"] <= target:
            task = s["pending"].pop(0)
            s["now"] = task["due"]
            if task["kind"] == "command":
                messages = self._receive(s["commands"][task["command_id"]])
            elif task["kind"] == "fill":
                messages = self._fill(task["request_id"], task["qty"], task["price"])
                if messages and task["duplicate"]:
                    messages.append(messages[0].copy())
            else:
                messages = [self._account(task)]
            if messages and s["fault"] not in ("offline", "expired"):
                delivered.extend(messages)
                for message in messages:
                    if (s["fault"] is None and message.get("complete", True)
                            and message.get("quote_at", s["now"]) == s["now"]):
                        s["last_ok"] = s["now"]
                    if message["kind"] == "fill":
                        s["last_fill"] = message["seq"]
                    elif message["kind"] == "account" and message["complete"]:
                        for event in reversed(message["events"]):
                            if event["kind"] == "fill":
                                s["last_fill"] = event["seq"]
                                break
        s["now"] = target
        return delivered
