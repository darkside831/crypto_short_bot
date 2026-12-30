import os

from crypto_short_bot.config import load_config
from crypto_short_bot.history import TradeHistory
from crypto_short_bot.paper_broker import PaperBroker
from crypto_short_bot.risk import RiskManager
from crypto_short_bot.runtime_state import RuntimeState


CONFIG = load_config()
HISTORY = TradeHistory()
RISK = RiskManager(CONFIG)
RUNTIME = RuntimeState()
BROKER = PaperBroker()


def live_activation_enabled() -> bool:
    return os.getenv("LIVE_TRADING_ACTIVATED", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }
