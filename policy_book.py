"""Single-symbol shadow book. No broker, order transport or external account references."""
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP

CAP = 10


class Book:
    """Each independent comparison starts flat, marked to market without forced liquidation."""

    def __init__(self, currency, capital, cost_bps):
        if (currency not in ("KRW", "USD") or type(capital) is not int or not 1 <= capital < 2**53
                or type(cost_bps) is not int or not 0 <= cost_bps <= 10000):
            raise ValueError("연구 원장 통화, 초기 자산과 왕복 비용을 확인하세요.")
        self.currency, self.capital, self.cost_bps = currency, capital, cost_bps
        self.cash = self.equity = self.peak = Decimal(capital)
        self.fees = Decimal(0)
        self.held = self.fills = self.pending = 0
        self.price = None
        self.target = None

    def _fee(self, gross):
        # This is a symmetric *scenario* cost, not a broker's fee schedule.
        value = gross * self.cost_bps / 20000
        if self.currency == "KRW":
            return value.quantize(Decimal(1), rounding=ROUND_DOWN)
        return value.quantize(Decimal(".01"), rounding=ROUND_HALF_UP)

    def _quantity(self):
        return max(0, min(CAP, int(self.equity * self.target / (10000 * self.price))) - self.held)

    def plan(self, target):
        if target is None:
            return 0
        if (self.price is None or type(target) is not int or not 0 <= target <= 1000
                or self.target is not None):
            raise ValueError("중복 판단 또는 가상 목표 비중 오류입니다.")
        self.target = target
        self.pending = self._quantity() if target else -self.held
        return self.pending

    def mark(self, close, volume, continuous):
        """Consume an intent only on the following minute. Unfilled shares expire immediately."""
        if (type(close) not in (int, Decimal) or close <= 0 or type(continuous) is not bool
                or type(volume) is not int or volume < 0
                or self.currency == "KRW" and type(close) is not int):
            raise ValueError("원장에 사용할 마감 1분봉을 확인하세요.")
        self.price = Decimal(close)
        self.equity = self.cash + self.held * self.price
        pending, self.pending = self.pending if continuous else 0, 0
        qty = min(abs(pending), volume)
        if pending > 0:
            # A lower future price cannot add to a decision already made.
            qty = min(qty, self._quantity())
            while qty and qty * self.price + self._fee(qty * self.price) > self.cash:
                qty -= 1
        self.target = None
        delta = qty if pending > 0 else -qty
        if qty:
            fee = self._fee(qty * self.price)
            self.cash -= delta * self.price + fee
            self.held += delta
            self.fees += fee
            self.equity = self.cash + self.held * self.price
            self.fills += 1
        self.peak = max(self.peak, self.equity)
        return delta

    def snapshot(self, symbol):
        if self.currency != "KRW":
            raise ValueError("국내 Q 정책에는 원화 연구 원장이 필요합니다.")
        return dict(cash=int(self.cash), available=int(self.cash), reserved=0,
                    peak=int(self.peak), equity=int(self.equity), positions={symbol:self.held}, open_orders=[])

    def summary(self):
        def money(amount):
            return int(amount) if self.currency == "KRW" else format(amount, "f")
        profit = self.equity - self.capital
        return dict(currency=self.currency, capital=self.capital, cost_bps=self.cost_bps,
                    cash=money(self.cash), equity=money(self.equity), profit=money(profit),
                    fees=money(self.fees), fills=self.fills, held=self.held,
                    return_pct=round(float(100 * profit / self.capital), 6))
