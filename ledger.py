"""Offline, one paper account, one asset. No networking or real broker adapter."""

from contextlib import contextmanager
from copy import deepcopy
import json
import sqlite3


ACCOUNT = "local-paper/demo/account-1/cash"
KEEP = "KEEP"
FINAL = {"FILLED", "CANCELLED", "REJECTED"}


def require(condition):
    if not condition:
        raise ValueError("invalid or inconsistent paper account data")


def natural(value):
    return type(value) is int and value >= 0


def order(side, qty, price, day, owner="strategy", filled=0, status="OPEN"):
    require(side in ("BUY", "SELL") and owner in ("strategy", "external"))
    require(natural(qty) and qty and natural(price) and price and natural(day))
    require(natural(filled) and filled <= qty)
    require(status in FINAL | {"OPEN", "UNKNOWN", "CANCELLING"})
    require((status == "FILLED") == (filled == qty))
    require(status != "REJECTED" or filled == 0)
    return dict(side=side, qty=qty, price=price, day=day, owner=owner,
                filled=filled, status=status)


def remaining(o):
    return 0 if o["status"] in FINAL else o["qty"] - o["filled"]


def balance(s):
    buys = [o for o in s["orders"].values() if o["side"] == "BUY"]
    sales = [o for o in s["orders"].values() if o["side"] == "SELL"]
    reserved = sum(remaining(o) * o["price"] for o in buys)
    return dict(available=s["cash"] - reserved, reserved=reserved,
                sellable=s["held"] - sum(map(remaining, sales)),
                max_held=s["held"] + sum(map(remaining, buys)))


def plan(s, target, cap):
    """Full cancellation before any replacement. Never net opposite orders."""
    if target == KEEP:
        return "KEEP", 0
    pending = [(key, o) for key, o in s["orders"].items() if remaining(o)]
    if any(o["owner"] != "strategy" for _, o in pending):
        return "EXTERNAL", 0
    # Tightening a cap can invalidate a pending buy even if the new request
    # also exceeds the cap. Do not sell existing holdings to meet it implicitly.
    if balance(s)["max_held"] > cap:
        for key, o in pending:
            if o["side"] == "BUY":
                return "CANCEL", key
    delta = target - s["held"]
    side = "BUY" if delta > 0 else "SELL"
    if delta > 0 and target > cap:
        # A rejected increase must not cancel a protective sell already in flight.
        return "LIMIT", 0
    for key, o in pending:
        if o["side"] != side:
            return "CANCEL", key
    waiting = sum(remaining(o) for _, o in pending)
    if waiting > abs(delta):
        return "CANCEL", pending[0][0]
    qty = abs(delta) - waiting
    return (side, qty) if qty else ("KEEP", 0)


def apply_report(s, key, filled, status, snapshot=False):
    """Cumulative fills include executions already reflected in snapshots."""
    o = s["orders"][key]
    require(status in FINAL | {"OPEN", "CANCEL_REJECTED"})
    require(natural(filled) and filled <= o["qty"])
    if not snapshot and status == "OPEN" and filled <= o["filled"]:
        if o["status"] != "UNKNOWN" or filled < o["filled"]:
            return
    require(filled >= o["filled"])
    if o["status"] in FINAL:
        require(status == o["status"] and filled == o["filled"])
        return
    if status == "CANCEL_REJECTED":
        require(not snapshot and o["status"] == "CANCELLING")
        status = "OPEN"
        s["locked"] = True
    if not snapshot and status == "OPEN" and o["status"] == "CANCELLING":
        status = "CANCELLING"
    units = (filled - o["filled"]) * (1 if o["side"] == "BUY" else -1)
    s["orders"][key] = order(**{**o, "filled": filled, "status": status})
    s["held"] += units
    s["cash"] -= units * o["price"]


class Ledger:
    """Store a small paper account as one SQLite row. Each open fences old work."""

    def __init__(self, path):
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.execute("CREATE TABLE IF NOT EXISTS ledger(id INTEGER PRIMARY KEY, state TEXT)")
        initial = dict(account=ACCOUNT, generation=0, config=1, version=0, latest=0,
                       enabled=False, locked=True, held=0, cash=0, orders={},
                       ticket=None, commands=[], loaded=False)
        self.db.execute("INSERT OR IGNORE INTO ledger VALUES(1, ?)", (json.dumps(initial),))
        with self._write() as s:
            require(s["account"] == ACCOUNT)
            s.update(enabled=False, locked=True, generation=s["generation"] + 1)
            self.session = s["generation"]

    def read(self):
        return json.loads(self.db.execute("SELECT state FROM ledger WHERE id=1").fetchone()[0])

    @contextmanager
    def _write(self):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            s = self.read()
            if hasattr(self, "session") and self.session != s["generation"]:
                raise RuntimeError("obsolete paper session")
            yield s
            self.db.execute("UPDATE ledger SET state=? WHERE id=1", (json.dumps(s),))

    def control(self, enabled, *, new_config=False):
        require(type(enabled) is bool and type(new_config) is bool)
        with self._write() as s:
            require(not enabled or not s["locked"])
            s.update(enabled=enabled, generation=s["generation"] + 1,
                     config=s["config"] + int(new_config))
            generation = s["generation"]
        self.session = generation

    def _merge(self, change, snapshot=False):
        with self._write() as s:
            candidate = deepcopy(s)
            try:
                change(candidate)
                b = balance(candidate)
                require(b["available"] >= 0 and b["sellable"] >= 0)
            except (KeyError, TypeError, ValueError):
                s.update(locked=True, enabled=False, version=s["version"] + 1)
                return False
            if snapshot:
                candidate["locked"] = False
            if candidate["locked"]:
                candidate["enabled"] = False
            if candidate != s:
                s.update(candidate, version=s["version"] + 1)
            return True

    def report(self, key, filled, status):
        return self._merge(lambda s: apply_report(s, key, filled, status))

    def reconcile(self, *, account, complete, since, held, available, sellable, orders,
                  rejected_cancels=()):
        """Full paper history including final orders, all pages, one coherent cut."""
        def merge(s):
            require(account == ACCOUNT and complete is True and natural(since))
            require(all(map(natural, (held, available, sellable))))
            require(type(orders) is dict and s["orders"].keys() <= orders.keys())
            for key, item in orders.items():
                require(isinstance(key, str) and key and item == order(**item))
                require(item["status"] in FINAL | {"OPEN"} and since <= item["day"])
                if key not in s["orders"]:
                    require(not s["loaded"] or item["owner"] == "external")
                    s["orders"][key] = order(**{**item, "filled": 0, "status": "OPEN"})
                current = s["orders"][key]
                if current["status"] == "CANCELLING" and item["status"] == "OPEN":
                    require(key in rejected_cancels)
                for field in ("owner", "day", "side", "qty", "price"):
                    require(current[field] == item[field])
                apply_report(s, key, item["filled"], item["status"], snapshot=True)
            if not s["loaded"]:
                s.update(held=held, cash=available + balance(s)["reserved"], loaded=True)
            b = balance(s)
            require((s["held"], b["available"], b["sellable"]) == (held, available, sellable))
        return self._merge(merge, snapshot=True)

    def issue(self, seq, day, expires):
        """Assign sequence before model evaluation. A later issue supersedes it."""
        with self._write() as s:
            require(natural(seq) and seq > s["latest"] and natural(day) and natural(expires))
            require(s["enabled"] and not s["locked"])
            ticket = {k: s[k] for k in ("account", "generation", "config", "version")}
            ticket.update(seq=seq, day=day, expires=expires)
            s.update(latest=seq, ticket=ticket)
            return ticket

    def submit(self, ticket, *, target, price, cap, now, allowed=False, force_reason=None):
        """Record a simulated attempt only. 'allowed' represents the final live gate."""
        with self._write() as s:
            if not s["ticket"] or s["ticket"] != ticket:
                return "STALE"
            s["ticket"] = None
            if (not natural(now) or now >= ticket["expires"] or
                    any(ticket[k] != s[k] for k in ("account", "generation", "config", "version"))):
                return "STALE"
            if not s["enabled"] or s["locked"]:
                return "BLOCKED"
            if any(o["status"] in ("UNKNOWN", "CANCELLING") for o in s["orders"].values()):
                return "WAIT"
            if not ((target == KEEP or natural(target)) and natural(price) and price and natural(cap)):
                return "INVALID"
            if force_reason is not None and not (
                    isinstance(force_reason, str) and force_reason.strip()
                    and natural(target) and target < s["held"]):
                return "INVALID"
            action, value = plan(s, target, cap)
            b = balance(s)
            if action == "BUY" and value * price > b["available"]:
                return "CASH"
            if action == "SELL" and value > b["sellable"]:
                return "SHARES"
            key = "demo-" + str(ticket["seq"])
            # Evaluate the local monitor after queueing and acquiring the ledger lock.
            # The callback must be read-only and perform no I/O.
            permission = allowed() if callable(allowed) else allowed
            if permission is not True:
                return "BLOCKED"
            if action == "CANCEL":
                s["orders"][value]["status"] = "CANCELLING"
            elif action in ("BUY", "SELL"):
                if key in s["orders"]:
                    return "DUPLICATE"
                s["orders"][key] = order(action, value, price, ticket["day"], status="UNKNOWN")
            else:
                return action
            s["commands"].append(dict(ticket=ticket, action=action, value=value, id=key,
                                      target=target, cap=cap, force_reason=force_reason))
            s["version"] += 1
            return action
