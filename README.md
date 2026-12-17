# ARGOS 매매 모듈 · argos-trading

통합 앱의 모의 계좌는 [portfolio.py](portfolio.py)에 저장한다. 한 SQLite 파일에서 여러 종목의 현금과 보유 수량을 관리하고 재시작 시 체결 내역과 예약을 복원한다. 외부 증권사 연결은 없다. 상위 저장소의 경로는 `modules/argos-trading`이다.

## 모의 계좌 사용

아래 예제는 이 저장소에서 임시 계좌를 열고 종목 두 개를 매수한다. 같은 폴더의 `paper.sqlite`에 보존하려면 `:memory:` 자리에 파일 경로를 넣는다.

```python
from contextlib import closing
from portfolio import Portfolio

with closing(Portfolio(":memory:", initial_cash=1_000_000)) as account:
    for symbol, price in [("005930", 90_000), ("000660", 150_000)]:
        state = account.trade(symbol, "buy", 1, price, request_id=f"example-{symbol}",
                              expected_version=account.snapshot()["version"],
                              allowed=lambda: True)
    print(state["available"], state["positions"])
```

예상 주문 가능액은 76만 원이다. 같은 주문 ID와 같은 거래 내용을 다시 보내면 추가 체결이 발생하지 않는다. 고정 허가 함수는 격리된 예제 전용이다.

## 단독 실행

SQLite를 포함한 Python 3.10 이상에서 이 저장소 최상위 폴더를 열고 실행한다. 추가 패키지나 키, 표준입력은 필요 없다.

```powershell
python -B run.py
python -B -m unittest discover
```

첫 명령은 **보유 8주, 대기 매수 5주, 목표 10주** 상황을 재현한다. 취소 요청 중 2주가 체결되고 남은 3주의 취소가 확정된다. 최종 보유량이 이미 10주이므로 새 주문은 없다. 두 번째 명령은 임시 파일 원장으로 재시작 복구를 포함한 [시나리오](SCENARIOS.md)를 검증한다.

## 단일 종목 취소 예제

[run.py](run.py)의 `demo()`는 호출할 때마다 [ledger.py](ledger.py)의 독립 메모리 원장을 만들고 한국어 한 줄 `summary`와 구조화된 `result`를 담은 사전을 반환한다. 명령줄에서는 같은 값을 UTF-8 JSON 한 줄로 출력한다. 이 예제는 통합 앱의 계좌를 변경하지 않는다.

| `result` 필드 | 의미와 정상 결과 |
|---|---|
| `actions` | 취소 요청 → 후속 명령 대기 → 유지. `["CANCEL", "WAIT", "KEEP"]` |
| `held`, `target` | 최종 보유량과 목표량이 각각 10주 |
| `reserved_before_confirmation_krw`, `reserved_krw` | 부분 체결 후 취소 확정 전 예약금 300원, 확정 후 0원 |
| `available_krw`, `recorded_commands` | 최종 주문 가능액 1,300원, 모의 취소 명령 한 건 |

모듈의 책임 범위, 호출 순서, 운영 전 준비는 [개발 지침](DEVELOPMENT.md)에 정리했다.
