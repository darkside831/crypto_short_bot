from dataclasses import dataclass
@dataclass
class Candidate:
    symbol: str
    change_24h_pct: float
    close: float
    trend_score: float = 0.0
    pullback_score: float = 0.0
    price_action_score: float = 0.0
    macd_score: float = 0.0
    rsi_score: float = 0.0
    volume_score: float = 0.0
    rejection_reasons: tuple[str, ...] = ()
    market_returns: tuple[tuple[int, float], ...] = ()

    @property
    def score(self) -> float:
        return (
            self.trend_score + self.pullback_score + self.price_action_score
            + self.macd_score + self.rsi_score + self.volume_score
        )


@dataclass
class Position:
    symbol: str
    entry_price: float
    current_price: float
    size: float
    margin: float
    leverage: int
    stop_loss_price: float
    unrealized_roi_pct: float = 0.0
    trailing_active: bool = False
    lowest_price: float | None = None
    trailing_stop_price: float | None = None
