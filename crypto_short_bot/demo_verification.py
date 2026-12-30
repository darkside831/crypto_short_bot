import os

from .exchange import ExchangeClient
from .live_broker import LiveBroker


class DemoVerification:
    def __init__(self):
        if not os.getenv("BINGX_DEMO_API_KEY") or not os.getenv("BINGX_DEMO_API_SECRET"):
            raise RuntimeError(
                "Demo credentials missing: set BINGX_DEMO_API_KEY and "
                "BINGX_DEMO_API_SECRET. Mainnet credentials are not allowed."
            )
        if os.getenv("LIVE_TRADING_ACTIVATED", "").strip().lower() in {
            "1",
            "true",
            "yes",
        }:
            raise RuntimeError(
                "Demo verification cannot run while LIVE_TRADING_ACTIVATED is enabled"
            )
        self.exchange = ExchangeClient("bingx", testnet=True)
        urls = str(self.exchange.exchange.urls)
        if "open-api-vst" not in urls:
            raise RuntimeError(
                "BingX demo/sandbox endpoints are not active in the CCXT session"
            )

    def run_read_only(self) -> dict:
        balance = self.exchange.authenticate()
        positions = self.exchange.fetch_positions()
        return {
            "demo_mode": True,
            "balance_retrieved": True,
            "positions_count": len(positions),
            "positions": positions,
        }

    def run_full_test(
        self,
        symbol: str = "BTC/USDT:USDT",
        margin: float = 2.0,
    ) -> dict:
        results = {}
        broker = LiveBroker(self.exchange)
        results["existing_positions"] = broker.synchronize()
        if broker.get_position():
            raise RuntimeError(
                "Demo test stopped because a position already exists"
            )

        position = broker.open_short(
            symbol,
            margin,
            emergency_stop_gross_roi_pct=5.0,
        )
        results["position_opened"] = position
        results["emergency_stop_verified"] = broker.verify_emergency_stop(symbol)

        trailing = broker.activate_trailing(
            activation_gross_roi_pct=5.0,
            trailing_distance_pct=0.6,
        )
        results["trailing_status"] = trailing

        close_result = broker.manual_close()
        results["close_response"] = close_result

        remaining = broker.synchronize()
        results["position_closed"] = remaining is None
        results["leftover_orders"] = self.exchange.fetch_open_orders(symbol)
        return results


if __name__ == "__main__":
    import argparse
    import json

    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--run-demo-test",
        action="store_true",
        help="execute a minimum-size demo position; never mainnet",
    )
    args = parser.parse_args()
    demo = DemoVerification()
    if args.run_demo_test:
        print(json.dumps(demo.run_full_test(), default=str, indent=2))
    else:
        print(json.dumps(demo.run_read_only(), default=str, indent=2))
