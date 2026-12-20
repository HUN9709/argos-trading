"""5.4 KRX order rehearsal. The only transport is a fresh local HTTP fixture."""
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime
from http.client import HTTPException
import json
import sqlite3

if __package__:
    from .kiwoom_adapter import Activity, LoopbackAdapter, Unknown, check, notices
    from .kiwoom_fixture import DAY, Fixture, ORDERS
    from .portfolio import Portfolio
    from .rehearsal import _BALANCES, _MESSAGES, _proposal, example
else:
    from kiwoom_adapter import Activity, LoopbackAdapter, Unknown, check, notices
    from kiwoom_fixture import DAY, Fixture, ORDERS
    from portfolio import Portfolio
    from rehearsal import _BALANCES, _MESSAGES, _proposal, example


def _result(scenario):
    return dict(scenario=scenario, strategy="price-volume.5m.v1", environment="local",
                alias="키움 규격 · 로컬 연습 계좌", transport="loopback", api_ids=[], notifications=0,
                decision_id=None, request_id=None, order_id=None, symbol=None, qty=0, filled=0,
                cancelled=0, fees=0, taxes=0, cash=10_000_000, reserved=0, available=10_000_000,
                positions={}, duplicates=0, local_requests=0, external_requests=0, locked=True,
                elapsed_ms=0, last_ok=None, restarted=False, reconciled=False, fill_ids=[], events=[],
                reason="새 합성 판단과 로컬 허가 필요 · 외부 주문 잠금")


class Trial:
    """One synthetic decision, one independent paper account, no outside orders or deposits."""

    def __init__(self, server, row, result):
        self.server = server
        self.wire = LoopbackAdapter(server)
        self.row = row
        self.start = datetime.fromisoformat(row["deadline"])
        self.out = result
        self.rid = "R-" + row["decision_id"]
        self.out.update(decision_id=row["decision_id"], symbol=row["symbol"],
                        qty=row["approved"], request_id=self.rid)
        self.ledger = Portfolio(":memory:", clock=self.now)
        self.ledger.db.executescript("""
            CREATE TABLE attempts(cid TEXT PRIMARY KEY, op TEXT UNIQUE, parent TEXT, qty INTEGER,
                                  price INTEGER, ord_no TEXT UNIQUE, status TEXT);
            CREATE TABLE activity(ord_no TEXT, fill_no TEXT, event TEXT, PRIMARY KEY(ord_no, fill_no));
        """)
        self.stopped = False

    def now(self):
        return self.start + (self.server.now - DAY)

    def allowed(self):
        return not self.stopped and self.start <= self.now() <= datetime.fromisoformat(self.row["expires_at"])

    def log(self, kind, **extra):
        state = self.ledger.snapshot()
        stamp = self.server.elapsed_ms / 1000
        event = dict(at=stamp, event_at=stamp, kind=kind, message=_MESSAGES[kind],
                     decision_id=self.row["decision_id"], request_id=self.rid, command_id=self.rid,
                     cash=state["cash"], reserved=state["reserved"], original_order_id=None,
                     qty=None, price=None, fee=None, tax=None, remaining=None, cancelled_qty=None,
                     order_id=None, fill_id=None)
        self.out["events"].append(dict(event, **extra))

    def attempt(self, *, order=None, cid=None):
        check((order is None) != (cid is None))
        key = "ord_no" if order else "cid"
        row = self.ledger.db.execute(f"SELECT * FROM attempts WHERE {key}=?", (order or cid,)).fetchone()
        check(row is not None)
        return row

    def issue(self, operation):
        """Never retry an attempt. Reserve and journal in one transaction before I/O."""
        check(self.allowed())
        qty, price, symbol = self.row["approved"], self.row["price"], self.row["symbol"]
        cid = self.rid + {"submit": "", "amend": "-A", "cancel": "-C"}[operation]
        parent = root = None
        with self.ledger.transaction() as db:
            check(not db.execute("SELECT 1 FROM attempts WHERE cid=? OR status!='accepted'", (cid,)).fetchone())
            if operation == "submit":
                self.ledger.reserve(symbol, "buy", qty, price, request_id=cid, expected_version=0,
                                    allowed=self.allowed, unknown=True, fee_bps=10, tax_bps=20)
            else:
                active, = self.ledger.snapshot()["open_orders"]
                check(active["status"] == "OPEN" and active["action"] == "buy" and active["symbol"] == symbol)
                qty = active["remaining"]
                parent = self.attempt(cid=active["request_id"])["ord_no"]
                root = self.attempt(cid=self.rid)["ord_no"]
                price = active["price"]
                if operation == "amend":
                    price -= 100
                else:
                    self.ledger.request_cancel(active["request_id"])
            db.execute("INSERT INTO attempts VALUES (?,?,?,?,?,NULL,'pending')",
                       (cid, operation, parent, qty, price))
            version = self.ledger.snapshot()["version"]
        if operation == "submit":
            self.log("submitted", qty=qty, price=price)
        try:
            order = self.wire.send(operation, "buy", symbol, qty, price, original=parent, root=root,
                                   allowed=lambda: self.allowed() and self.ledger.snapshot()["version"] == version)
        except Unknown:
            self.stopped = True
            self.log("unknown", command_id=cid)
            return
        with self.ledger.transaction() as db:
            db.execute("UPDATE attempts SET ord_no=?, status=? WHERE cid=?",
                       (order, "ack" if order else "rejected", cid))
        if not order:
            self.stopped = True

    def apply(self, event, remaining=None):
        """Apply an acknowledgement or a single fill only after matching its ledger intent."""
        ticket = self.attempt(order=event.order)
        cid = ticket["cid"]
        check(event.symbol == self.row["symbol"] and event.side == "buy"
              and (event.operation, event.qty, event.price, event.original) ==
              (ticket["op"], ticket["qty"], ticket["price"], ticket["parent"] or "0000000"))
        original = self.attempt(order=event.original)["cid"] if ticket["parent"] else cid
        detail = dict(order_id=event.order, original_order_id=ticket["parent"], command_id=cid,
                      request_id=cid if event.units else original, price=event.price, qty=event.qty)
        with self.ledger.transaction() as db:
            payload = json.dumps(asdict(event), sort_keys=True)
            prior = db.execute("SELECT event FROM activity WHERE ord_no=? AND fill_no=?",
                               (event.order, event.fill)).fetchone()
            if prior:
                check(prior[0] == payload)
                self.out["duplicates"] += 1
                self.log("duplicate", **dict(detail, fill_id=event.fill if event.units else None,
                                              qty=event.units or event.qty))
                return
            if event.units:
                check(ticket["status"] == "accepted")
                self.ledger.fill(cid, event.units, event.execution, fill_id=event.fill,
                                 fee=event.fee, tax=event.tax)
                kind = "fill"
                detail.update(qty=event.units, price=event.execution, fee=event.fee, tax=event.tax,
                              fill_id=event.fill)
            else:
                check(ticket["status"] == "ack")
                if event.operation == "submit":
                    self.ledger.confirm(cid, verified=True)
                    kind = "accepted"
                elif event.operation == "amend":
                    self.ledger.replace(original, replacement_id=cid, price=event.price, verified=True)
                    kind = "amended"
                else:
                    self.ledger.cancel(original)
                    kind = "cancelled"
                    detail.update(cancelled_qty=event.qty)
                db.execute("UPDATE attempts SET status='accepted' WHERE cid=?", (cid,))
            active = self.ledger.snapshot()["open_orders"]
            actual = next((o["remaining"] for o in active if o["request_id"] == cid), 0)
            check(remaining is None or actual == remaining)
            detail.update(remaining=actual)
            db.execute("INSERT INTO activity VALUES (?,?,?)", (event.order, event.fill, payload))
        if kind == "accepted":
            self.out["order_id"] = event.order
        elif kind == "cancelled":
            self.out["cancelled"] = event.qty
        elif kind == "fill":
            self.out["filled"] += event.units
            self.out["fill_ids"].append(event.fill)
        self.log(kind, **detail)

    def receive(self):
        try:
            while self.server.notices:
                for event, remaining in notices(self.server.notices.pop(0)):
                    self.apply(event, remaining)
                    self.out["notifications"] += 1
        except Exception:
            self.stopped = True
            raise

    def restart(self):
        self.stopped = True
        image = self.ledger.db.serialize()
        self.ledger.close()
        self.ledger = Portfolio(":memory:", clock=self.now)
        self.ledger.db.deserialize(image)
        self.wire = LoopbackAdapter(self.server)
        self.out["restarted"] = True
        self.log("restarted")

    def _match(self, result):
        db = self.ledger.db
        activity = result["history"]
        stored = [Activity(**json.loads(r[0])) for r in db.execute("SELECT event FROM activity ORDER BY rowid")]
        check(stored == activity[:len(stored)])
        unresolved = db.execute("SELECT * FROM attempts WHERE status!='accepted'").fetchall()
        if unresolved:
            ticket, = unresolved
            check(ticket["cid"] == self.rid and ticket["op"] == "submit" and not stored)
            if ticket["status"] == "rejected":
                check(not activity)
                self.ledger.reject_unknown(self.rid, verified=True)
                db.execute("UPDATE attempts SET status='closed' WHERE cid=?", (self.rid,))
                self.log("rejected")
            else:
                # This *local* account has no concurrent orders or deposits. Never infer an
                # identity from symbol/price alone on a real or shared broker account.
                first, = [event for event in activity if not event.units]
                check(activity[0] == first and ticket["ord_no"] in (None, first.order))
                db.execute("UPDATE attempts SET status='ack',ord_no=? WHERE cid=?", (first.order, self.rid))
        for event in activity[len(stored):]:
            self.apply(event)
        check(not db.execute("SELECT 1 FROM attempts WHERE status NOT IN ('accepted','closed')").fetchone())
        state = self.ledger.snapshot()
        pending = {self.attempt(cid=o["request_id"])["ord_no"]:
                   tuple(o[k] for k in ("symbol", "action", "qty", "price", "remaining"))
                   for o in state["open_orders"]}
        check(pending == result["pending"] and result["cash"] - result["available"] == state["reserved"]
              and all(result[k] == state[k] for k in ("positions", "sellable", "cash", "available"))
              and sum(e.fee for e in activity) == state["fees"]
              and sum(e.tax for e in activity) == state["taxes"])

    def reconcile(self):
        self.stopped = True
        self.out["reconciled"] = False
        backup = deepcopy(self.out)
        try:
            statement = self.wire.query()
            with self.ledger.transaction():
                self._match(statement)
        except Exception:
            self.out.update(backup)
            raise
        self.log("reconciled")
        self.out.update(reconciled=True, last_ok=self.server.elapsed_ms / 1000,
                        reason="키움 규격 로컬 조회·체결·현금 대조 일치 · 외부 송신 잠금")

    def run(self):
        self.issue("submit")
        if not self.stopped:
            self.server.fill(duplicate=True)
            self.receive()
            self.issue("amend")
            self.server.fill()
            self.receive()
            self.issue("cancel")
            self.receive()
        self.restart()
        self.reconcile()


def simulate(evaluation, scenario="normal", *, used=None):
    """Use only a fresh, local rehearsal permit. The caller persists consumed IDs."""
    if scenario not in ("normal", "reject", "unknown", "blocked"):
        raise ValueError("로컬 규격 시험을 선택하세요.")
    result = _result(scenario)
    if scenario == "blocked":
        return result
    try:
        row = _proposal(evaluation)
    except (KeyError, StopIteration, TypeError, ValueError, AttributeError, OverflowError):
        return result
    if used is not None:
        if row["decision_id"] in used:
            result["reason"] = "이미 사용한 판단 · 재제출 금지"
            return result
        used.add(row["decision_id"])
    else:
        evaluation["consumed"] = row["decision_id"]
    fixture = Fixture(scenario)
    trial = None
    try:
        with fixture.running():
            trial = Trial(fixture, row, result)
            trial.run()
    except (OSError, HTTPException, sqlite3.Error, KeyError, TypeError, ValueError, RuntimeError,
            AttributeError, IndexError, OverflowError, RecursionError):
        result.update(reconciled=False, reason="로컬 대조 실패 · 재제출 금지 및 잠금 유지")
    finally:
        if trial:
            try:
                state = trial.ledger.snapshot()
                result.update({k: state[k] for k in _BALANCES})
            finally:
                trial.ledger.close()
    result.update(elapsed_ms=fixture.elapsed_ms, api_ids=fixture.calls,
                  local_requests=sum(api in ORDERS for api in fixture.calls))
    return result


if __name__ == "__main__":
    import argparse
    import sys

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", choices=["normal", "reject", "unknown", "blocked"],
                        default="normal", nargs="?")
    sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(simulate(example(), parser.parse_args().scenario), ensure_ascii=False))
