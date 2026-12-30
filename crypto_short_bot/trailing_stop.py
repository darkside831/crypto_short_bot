from dataclasses import dataclass


@dataclass
class TrailingStopState:
    entry_price: float
    lowest_price: float
    trailing_active: bool = False
    trailing_stop_price: float | None = None
    emergency_stop_price: float = 0.0

    @classmethod
    def from_entry(
        cls,
        entry_price: float,
        leverage: float,
        trailing_activation_gross_roi_pct: float,
        trailing_distance_pct: float,
        emergency_stop_gross_roi_pct: float,
    ) -> "TrailingStopState":
        leverage = max(float(leverage), 1.0)
        activation_move = float(trailing_activation_gross_roi_pct) / (100.0 * leverage)
        distance = float(trailing_distance_pct) / 100.0
        emergency_move = float(emergency_stop_gross_roi_pct) / (100.0 * leverage)
        return cls(
            entry_price=float(entry_price),
            lowest_price=float(entry_price),
            trailing_active=False,
            trailing_stop_price=None,
            emergency_stop_price=float(entry_price) * (1.0 + emergency_move),
        )

    def gross_roi_pct(self, current_price: float, leverage: float) -> float:
        if self.entry_price <= 0:
            return 0.0
        return ((self.entry_price - current_price) / self.entry_price) * float(leverage) * 100.0

    def update(
        self,
        current_price: float,
        leverage: float,
        activation_gross_roi_pct: float,
        trailing_distance_pct: float,
    ) -> tuple[bool, float | None]:
        """Update a SHORT trailing stop and return whether it fired."""
        current_price = float(current_price)
        if not self.trailing_active:
            if self.gross_roi_pct(current_price, leverage) >= float(activation_gross_roi_pct):
                self.trailing_active = True
                self.lowest_price = current_price
                distance = float(trailing_distance_pct) / 100.0
                self.trailing_stop_price = current_price * (1.0 + distance)

        if not self.trailing_active:
            return False, None

        if current_price < self.lowest_price:
            self.lowest_price = current_price
            distance = float(trailing_distance_pct) / 100.0
            candidate = current_price * (1.0 + distance)
            if self.trailing_stop_price is None or candidate < self.trailing_stop_price:
                self.trailing_stop_price = candidate

        should_close = current_price >= self.trailing_stop_price
        if should_close:
            return True, self.trailing_stop_price
        return False, self.trailing_stop_price

    def should_emergency_close(self, current_price: float) -> bool:
        return float(current_price) >= self.emergency_stop_price

    @classmethod
    def restore(
        cls,
        entry_price: float,
        lowest_price: float,
        trailing_active: bool,
        trailing_stop_price: float | None,
        emergency_stop_price: float,
        trailing_distance_pct: float = 0.6,
    ) -> "TrailingStopState":
        """Restore exchange/restart state without opening or reversing a position."""
        entry = float(entry_price)
        lowest = float(lowest_price)
        emergency = float(emergency_stop_price)
        if trailing_active:
            lowest = min(lowest, entry)
            if trailing_stop_price is not None:
                distance = float(trailing_distance_pct) / 100.0
                trailing_stop_price = max(
                    float(trailing_stop_price),
                    lowest * (1.0 + distance),
                )
        return cls(entry, lowest, trailing_active, trailing_stop_price, emergency)


def calculate_realized_net_pnl(
    margin: float,
    entry_price: float,
    exit_price: float,
    leverage: float,
    entry_fee: float = 0.0,
    exit_fee: float = 0.0,
    funding_paid: float = 0.0,
    slippage: float = 0.0,
) -> float:
    """Calculate SHORT realized P/L after fees, funding, and slippage."""
    if entry_price <= 0:
        return 0.0
    gross_pnl = (
        float(margin)
        * float(leverage)
        * ((float(entry_price) - float(exit_price)) / float(entry_price))
    )
    return gross_pnl - float(entry_fee) - float(exit_fee) - float(funding_paid) - float(slippage)

