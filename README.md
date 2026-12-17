# ARGOS 매매 모듈 · argos-trading

[portfolio.py](portfolio.py)의 모의 원장은 SQLite 파일 하나에 다종목 거래, 예약, 입출금과 일별 결산을 보존한다. 수수료와 매도세는 선택한 가상 요율에 따라 체결마다 계산한다. 이 모듈은 실제 증권사에 연결하지 않는다. 상위 저장소의 경로는 `modules/argos-trading`이다.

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

## 가상 거래일과 비용

시뮬레이션 기본 비용은 0원이다. 주문에 `fee_bps=10, tax_bps=20`을 지정하면 10만 원을 매수할 때 수수료 100원이 발생한다. 같은 금액을 매도할 때는 수수료 100원과 매도세 200원을 차감한다. 실제 계좌의 비용이나 결제 규정을 나타내는 값은 아니다.

모의 원장은 거래 직후 현금을 갱신한다. 매도 대금은 즉시 재매수에 사용할 수 있고, 주말을 건너뛴 둘째 평일에 출금 가능액에 반영된다. 주문 가능액과 출금 가능액을 구분해 확인한다. `advance_day`로 일별 손익을 확정할 때 입출금을 제외하고 이미 반영한 수수료와 세금을 다시 빼지 않는다.

이전 형식의 파일을 처음 열면 기존 주문, 체결, 현금과 원가를 유지하며 새 구조로 전환한다. 취소 요청과 외부 수동 주문의 예약은 재시작해도 유지한다. 접수 결과가 불분명한 주문은 대조가 끝날 때까지 다시 보내지 않는다.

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
