"""One-shot local-only 5.4 exercise. The only transport is an in-process MockBroker."""
from datetime import datetime, timedelta
import json
import re

if __package__:
    from .broker import MockBroker
    from .portfolio import KST, Portfolio
else:
    from broker import MockBroker
    from portfolio import KST, Portfolio


_START_CASH = 10_000_000
_STRATEGY = "price-volume.5m.v1"
_BALANCES = ("cash", "available", "reserved", "fees", "taxes", "positions", "sellable")
_ORDER = ("request_id", "symbol", "action", "qty", "price", "remaining", "fee_bps", "tax_bps")
_MESSAGES = {
    "submitted": "신규 요청 · 접수 대기", "accepted": "원주문 접수", "fill": "부분 체결",
    "duplicate": "같은 체결 통지 무시", "amended": "잔량 정정 접수", "cancelled": "잔량 취소 확정",
    "rejected": "로컬 서버 거절 · 예약 해제", "unknown": "접수 응답 유실 · 재제출 금지",
    "incomplete": "조회 누락 · 예약과 잠금 유지", "restarted": "거래 중지 상태로 재시작",
    "reconciled": "전체 조회와 원장 일치",
}


def _check(value):
    if not value:
        raise ValueError("로컬 원장과 서버가 일치하지 않습니다.")


def _proposal(evaluation):
    """Check the trusted caller's local exercise scope again at reservation time."""
    permit = evaluation["local_permit"]
    state = evaluation["account"]
    row = next(r for r in evaluation["rows"] if r["decision_id"] == permit["decision_id"])
    _check(evaluation["version"] == "observation.v1" and evaluation["strategy"] == _STRATEGY
           and evaluation["source"] == "normal" and evaluation["rehearsal"] is True
           and evaluation["external_requests"] == 0 and not evaluation.get("consumed")
           and evaluation["run_id"] and evaluation["plan"]["blocked"] is False
           and row["symbol"] in evaluation["plan"]["active"]
           and permit == dict(environment="local", run_id=evaluation["run_id"],
                             **{k: row[k] for k in ("decision_id", "symbol", "approved", "price",
                                                    "deadline", "expires_at")}))
    _check(state["cash"] == state["available"] == _START_CASH and state["reserved"] == 0
           and not state["open_orders"] and not state["positions"] and not state["sellable"]
           and state["locked"] is False and state["day"] == "2026-12-18" and state["version"] == 0
           and (state["cap"], state["fee_bps"], state["tax_bps"]) == (10, 10, 20))
    qty, price = row["approved"], row["price"]
    _check(re.fullmatch("[0-9a-f]{32}", row["decision_id"]) and re.fullmatch("[0-9]{6}", row["symbol"])
           and row["valid"] is True and row["action"] == "buy" and row["candidate"] is True
           and row["intent"] == "INCREASE_TO" and row["target_bps"] == 1000
           and type(price) is int and price > 100 and type(qty) is int and 3 <= qty <= state["cap"]
           and qty <= row["requested"] == _START_CASH // (10 * price)
           and row["fee"] == price * qty * 10 // 10000 and row["tax"] == 0)
    start = datetime.fromisoformat(row["deadline"])
    _check(start.tzinfo == KST and start.date().isoformat() == state["day"]
           and datetime.fromisoformat(row["expires_at"]) == start + timedelta(seconds=5)
           and row["completed_at"] is None)
    return row


def _orders(state):
    return sorted(tuple(order[k] for k in _ORDER) for order in state["open_orders"])


class _Exercise:
    """Separate SQLite ledger, simulated exchange and ordered notification journal."""

    def __init__(self, row, result):
        self.out = result
        self.start = datetime.fromisoformat(row["deadline"])
        self.server = MockBroker()
        self.ledger = Portfolio(":memory:", clock=self.clock)
        self.row = row
        self.rid = "R-" + row["decision_id"]
        self.history = []
        self.commands = []
        self.ids = {}
        self.stopped = False

    def clock(self):
        return self.start + timedelta(seconds=self.server.health()["now"])

    def _log(self, kind, event=None):
        state = self.ledger.snapshot()
        event = event or {}
        detail = {key: event.get(key) for key in ("order_id", "original_order_id", "command_id",
                                                   "fill_id", "qty", "price", "fee", "tax", "remaining",
                                                   "cancelled_qty")}
        self.out["events"].append(dict(detail, kind=kind, at=self.server.health()["now"],
                                       event_at=event.get("at"), message=_MESSAGES[kind],
                                       decision_id=self.row["decision_id"],
                                       request_id=event.get("request_id", self.rid),
                                       cash=state["cash"], reserved=state["reserved"]))

    def _receive(self, event):
        kind, seq = event["kind"], event["seq"]
        _check(1 <= seq <= len(self.history) + 1)
        if seq <= len(self.history):
            _check(self.history[seq - 1] == event)
            if kind == "fill":
                self.out["duplicates"] += 1
                self._log("duplicate", event)
            return
        rid, cid = event["request_id"], event["command_id"]
        order = next(o for o in self.ledger.snapshot()["open_orders"] if o["request_id"] == rid)
        _check(cid in self.commands and all(order[k] == event[k]
                                           for k in ("symbol", "action", "fee_bps", "tax_bps")))
        if kind == "fill":
            _check(self.ids[rid] == event["order_id"] and rid == cid
                   and event["fill_id"] not in self.out["fill_ids"]
                   and event["qty"] + event["remaining"] == order["remaining"]
                   and event["cumulative_qty"] + event["remaining"] == order["qty"])
            state = self.ledger.fill(rid, event["qty"], event["price"], fill_id=event["fill_id"],
                                     fee=event["fee"], tax=event["tax"])
            _check(state["cash"] == event["cash_after"] and state["positions"][order["symbol"]] == event["held"])
            self.out["fill_ids"].append(event["fill_id"])
            self.out["filled"] += event["qty"]
        else:
            _check(cid not in self.ids and event["order_id"] not in self.ids.values()
                   and event["original_order_id"] == self.ids.get(rid))
            if kind in ("accepted", "rejected"):
                _check(cid == rid == self.rid and order["status"] == "UNKNOWN"
                       and event["price"] == order["price"] and event["qty"] == order["qty"])
                self.out["order_id"] = event["order_id"]
                if kind == "accepted":
                    self.ledger.confirm(rid, verified=True)
                else:
                    self.ledger.reject_unknown(rid, verified=True)
            elif kind == "amended":
                _check(event["remaining"] == event["qty"] == order["remaining"]
                       and event["price"] == order["price"] - 100 and cid == self.rid + "-A")
                self.ledger.replace(rid, replacement_id=cid, price=event["price"], verified=True)
            else:
                _check(kind == "cancelled" and event["cancelled_qty"] == order["remaining"]
                       and order["status"] == "CANCELLING" and cid == self.rid + "-C")
                self.ledger.cancel(rid)
                self.out["cancelled"] = event["cancelled_qty"]
            self.ids[cid] = event["order_id"]
        self.history.append(event)
        self._log(kind, event)

    def _query(self, *, complete=True, delay=1):
        query = self.server.query(complete=complete, delay=delay)
        response, = self.server.advance(delay)
        _check(response["query_id"] == query and response["complete"] is complete)
        if not complete:
            self._log("incomplete")
            return
        _check(response["processed"] == self.commands and not response["in_flight"]
               and response["quote_at"] == response["at"]
               and response["seq"] == len(response["events"]) >= len(self.history)
               and response["events"][:len(self.history)] == self.history)
        for event in response["events"][len(self.history):]:
            self._receive(event)
        state = self.ledger.snapshot()
        _check(all(state[k] == response[k] for k in _BALANCES) and _orders(state) == _orders(response)
               and all(o["order_id"] == self.ids[o["request_id"]] for o in response["open_orders"]))

    def _restart(self):
        self.stopped = True
        image = self.ledger.db.serialize()
        self.ledger.close()
        self.server = MockBroker(state=json.loads(json.dumps(self.server.state)))
        self.ledger = Portfolio(":memory:", clock=self.clock)
        self.ledger.db.deserialize(image)
        self.out["restarted"] = True
        self._log("restarted")

    def _allowed(self):
        return (not self.stopped and not self.server.health()["fault"]
                and self.clock() <= datetime.fromisoformat(self.row["expires_at"]))

    def run(self, scenario):
        qty, price, symbol = self.row["approved"], self.row["price"], self.row["symbol"]
        rid = self.rid
        self._query(delay=0)
        self.ledger.reserve(symbol, "buy", qty, price, request_id=rid, expected_version=0,
                            allowed=self._allowed, unknown=True, fee_bps=10, tax_bps=20)
        _check(self._allowed())
        outcome = {"normal": "normal", "reject": "rejected", "unknown": "lost_partial"}[scenario]
        self.server.submit(rid, symbol, "buy", qty, price, fee_bps=10, tax_bps=20, outcome=outcome)
        self.commands.append(rid)
        self._log("submitted", dict(qty=qty, price=price, command_id=rid))
        for event in self.server.advance():
            self._receive(event)
        if scenario == "normal":
            self._query(delay=0)
            _check(self._allowed() and self.history[-1]["kind"] == "accepted")
            self.server.amend(rid, rid + "-A", price - 100)
            self.commands.append(rid + "-A")
            self.server.schedule_fill(rid, 1, duplicate=True)
            for event in self.server.advance(2):
                self._receive(event)
            self._query(delay=0)
            self.ledger.request_cancel(rid + "-A")
            _check(self._allowed())
            self.server.cancel(rid + "-A", rid + "-C")
            self.commands.append(rid + "-C")
            self.server.schedule_fill(rid + "-A", 1)
            for event in self.server.advance(2):
                self._receive(event)
        elif scenario == "unknown":
            _check(not self.history)
            self._log("unknown")
            self._query(complete=False)
        self._restart()
        self._query()
        _check(self.server.health()["sent"] == len(self.commands) == (3 if scenario == "normal" else 1))
        _check(self.history[-1]["kind"] == {"normal": "cancelled", "unknown": "fill",
                                             "reject": "rejected"}[scenario])
        self._log("reconciled")
        reason = {"normal": "정정·취소 중 체결 반영 · 재시작 후 잔고 일치",
                  "reject": "거절 확인 · 예약 해제 후 잔고 일치",
                  "unknown": "재제출 없이 부분 체결 확인 · 잔량 예약 유지"}
        self.out.update(reconciled=True, reason=reason[scenario])


def simulate(evaluation, scenario, *, used=None):
    """Consume one fresh local permit. The app persists used IDs across invocations."""
    result = dict(scenario=scenario, strategy=_STRATEGY, environment="local", alias="로컬 연습 계좌",
                  decision_id=None, request_id=None, order_id=None, symbol=None, qty=0, filled=0,
                  cancelled=0, fees=0, taxes=0, cash=_START_CASH, reserved=0, available=_START_CASH,
                  positions={}, duplicates=0, local_requests=0, external_requests=0, locked=True,
                  elapsed_ms=0, last_ok=None, restarted=False, reconciled=False, fill_ids=[], events=[],
                  reason="새 합성 판단과 로컬 허가 필요 · 외부 주문 잠금")
    if scenario not in ("normal", "reject", "unknown", "blocked"):
        raise ValueError("로컬 모의 시나리오를 확인하세요.")
    if scenario == "blocked":
        return result
    try:
        row = _proposal(evaluation)
    except (KeyError, StopIteration, TypeError, ValueError):
        return result
    decision_id = row["decision_id"]
    result.update(decision_id=decision_id, symbol=row["symbol"])
    if used is not None:
        if decision_id in used:
            result["reason"] = "이미 사용한 판단 · 재제출 금지"
            return result
        used.add(decision_id)
    else:
        evaluation["consumed"] = decision_id
    exercise = _Exercise(row, result)
    result.update(request_id=exercise.rid, qty=row["approved"])
    try:
        exercise.run(scenario)
    except (ValueError, StopIteration, KeyError, IndexError):
        result.update(reconciled=False, reason="대조 실패 · 재제출 금지 및 잠금 유지")
    finally:
        state, health = exercise.ledger.snapshot(), exercise.server.health()
        exercise.ledger.close()
    result.update({k: state[k] for k in _BALANCES})
    result.update(last_ok=health["last_ok"], elapsed_ms=health["now"] * 1000,
                  local_requests=health["sent"])
    return result


def example():
    """Independent contract fixture for the CLI. The integrated app uses new observations."""
    permit = dict(run_id="standalone", environment="local", decision_id="a" * 32,
                  symbol="000660", approved=10, price=91_700,
                  deadline="2026-12-18T09:10:02+09:00", expires_at="2026-12-18T09:10:07+09:00")
    row = dict(permit, candidate=True, intent="INCREASE_TO", target_bps=1000,
               requested=10, fee=917, tax=0, action="buy", valid=True, completed_at=None)
    account = dict(cash=_START_CASH, available=_START_CASH, reserved=0, positions={}, sellable={},
                   open_orders=[], locked=False, cap=10, fee_bps=10, tax_bps=20, version=0, day="2026-12-18")
    return dict(version="observation.v1", strategy=_STRATEGY, source="normal", rehearsal=True,
                run_id=permit["run_id"], plan=dict(active=[row["symbol"]], blocked=False),
                external_requests=0, account=account, rows=[row], local_permit=permit)


if __name__ == "__main__":
    import argparse
    import sys

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", nargs="?", choices=["normal", "reject", "unknown", "blocked"],
                        default="normal")
    sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(simulate(example(), parser.parse_args().scenario), ensure_ascii=False))
