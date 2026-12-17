"""Replay a cancellation and a late fill against a fresh paper ledger."""

import json
import sys
from contextlib import closing

if __package__:
    from .ledger import ACCOUNT, Ledger, balance, order
else:
    from ledger import ACCOUNT, Ledger, balance, order


def demo():
    day = 20261217
    ledger = Ledger(":memory:")
    with closing(ledger.db):
        if not ledger.reconcile(
            account=ACCOUNT, complete=True, since=day, held=8, available=1000,
            sellable=8, orders={"old": order("BUY", 5, 100, day)},
        ):
            raise RuntimeError("초기 모의 잔고 대조 실패")
        ledger.control(True)

        def decide(seq):
            ticket = ledger.issue(seq, day, expires=60)
            return ledger.submit(ticket, target=10, price=100, cap=10, now=seq, allowed=True)

        cancel = decide(1)
        if cancel != "CANCEL" or not ledger.report("old", 2, "OPEN"):
            raise RuntimeError("모의 취소 요청 또는 부분 체결 반영 실패")
        waiting = decide(2)
        partial = ledger.read()
        if waiting != "WAIT" or not ledger.report("old", 2, "CANCELLED"):
            raise RuntimeError("모의 취소 대기 또는 취소 확인 실패")
        final = decide(3)
        state = ledger.read()
        if final != "KEEP" or len(state["commands"]) != 1:
            raise RuntimeError("모의 취소 이후 예상하지 않은 추가 주문")
        return {
            "summary": (f"모의 취소 도중 2주 체결, 잔여 3주 취소. "
                        f"보유 {state['held']}주로 목표에 도달해 추가 주문이 없습니다."),
            "result": {
                "actions": [cancel, waiting, final],
                "held": state["held"],
                "target": 10,
                "reserved_before_confirmation_krw": balance(partial)["reserved"],
                "reserved_krw": balance(state)["reserved"],
                "available_krw": balance(state)["available"],
                "recorded_commands": len(state["commands"]),
            },
        }


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(demo(), ensure_ascii=False))
