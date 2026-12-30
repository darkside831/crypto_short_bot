class OrderManager:
    def __init__(self, exchange_client):
        self.exchange = exchange_client.exchange

    def place_reduce_only_stop(self, symbol: str, amount: float, stop_price: float) -> dict:
        params = {"reduceOnly": True, "stopPrice": stop_price}
        return self.exchange.create_order(
            symbol,
            "stop",
            "sell",
            amount,
            stop_price,
            params=params,
        )

    def place_reduce_only_trailing_stop(
        self,
        symbol: str,
        amount: float,
        activation_price: float,
        trailing_distance_pct: float,
    ) -> dict:
        method = getattr(self.exchange, "create_trailing_percent_order", None)
        if callable(method):
            return method(
                symbol,
                "sell",
                amount,
                float(trailing_distance_pct) / 100.0,
                params={"reduceOnly": True, "activationPrice": activation_price},
            )
        raise RuntimeError(
            "Exchange does not support native trailing-percent sell orders"
        )

    def cancel_order(self, order_id: str, symbol: str) -> None:
        self.exchange.cancel_order(order_id, symbol)

    def open_short(self, symbol: str, amount: float) -> dict:
        response = self.exchange.create_order(
            symbol,
            "market",
            "sell",
            amount,
            params={"reduceOnly": False},
        )
        order_id = response.get("id")
        if not order_id:
            raise RuntimeError("Exchange returned no entry order ID")
        order = self.verify_order(symbol, order_id)
        status = str(order.get("status", "")).lower()
        remaining = float(order.get("remaining") or 0)
        filled = float(order.get("filled") or 0)
        if status not in {"closed", "filled"} or remaining > 0 or filled <= 0:
            raise RuntimeError(
                f"Entry fill is not complete: status={status}, filled={filled}, remaining={remaining}"
            )
        return order

    def open_short_with_attached_stop(
        self,
        symbol: str,
        amount: float,
        estimated_entry_price: float,
        emergency_stop_gross_roi_pct: float,
        leverage: int = 5,
    ) -> dict:
        """Submit a SHORT with BingX/CCXT attached stop-loss protection."""
        emergency_move = float(emergency_stop_gross_roi_pct) / (100.0 * float(leverage))
        estimated_stop = float(estimated_entry_price) * (1.0 + emergency_move)
        response = self.exchange.create_order(
            symbol,
            "market",
            "sell",
            amount,
            params={
                "reduceOnly": False,
                "stopLoss": {
                    "triggerPrice": estimated_stop,
                    "triggerPriceType": "mark",
                    "type": "STOP_MARKET",
                    "quantity": amount,
                },
            },
        )
        order_id = response.get("id")
        if not order_id:
            raise RuntimeError("Exchange returned no protected-entry order ID")
        order = self.verify_order(symbol, order_id)
        status = str(order.get("status", "")).lower()
        remaining = float(order.get("remaining") or 0)
        filled = float(order.get("filled") or 0)
        if status not in {"closed", "filled"} or remaining > 0 or filled <= 0:
            raise RuntimeError(
                f"Protected entry fill is not complete: status={status}, "
                f"filled={filled}, remaining={remaining}"
            )
        return order

    def place_emergency_buy_stop(self, symbol: str, amount: float, stop_price: float) -> dict:
        response = self.exchange.create_order(
            symbol,
            "stop",
            "buy",
            amount,
            stop_price,
            params={
                "reduceOnly": True,
                "triggerPrice": stop_price,
            },
        )
        order_id = response.get("id")
        if not order_id:
            raise RuntimeError("Exchange returned no emergency stop order ID")
        return self.verify_order(symbol, order_id)

    def place_reduce_only_buy_trailing(
        self,
        symbol: str,
        amount: float,
        activation_gross_roi_pct: float,
        trailing_distance_pct: float,
        entry_price: float,
        leverage: int,
    ) -> dict:
        activation_move = activation_gross_roi_pct / (100.0 * float(leverage))
        activation_price = float(entry_price) * (1.0 - activation_move)
        method = getattr(self.exchange, "create_trailing_percent_order", None)
        if callable(method):
            response = method(
                symbol,
                "market",
                "buy",
                amount,
                None,
                float(trailing_distance_pct),
                float(entry_price)
                * (1.0 - float(activation_gross_roi_pct) / (100.0 * float(leverage))),
                params={
                    "reduceOnly": True,
                },
            )
        else:
            raise RuntimeError(
                "BingX-native trailing-percent BUY stop is unavailable; "
                "disconnect-safe manual trailing can only update after activation"
            )
        order_id = response.get("id")
        if not order_id:
            raise RuntimeError("Exchange returned no trailing-stop order ID")
        return self.verify_order(symbol, order_id)

    def verify_order(self, symbol: str, order_id: str) -> dict:
        order = self.exchange.fetch_order(order_id, symbol)
        status = str(order.get("status", "")).lower()
        if status in {"rejected", "canceled", "cancelled", "expired"}:
            raise RuntimeError(f"Order {order_id} ended with status {status}")
        if status in {"closed", "filled"}:
            remaining = float(order.get("remaining") or 0)
            filled = float(order.get("filled") or 0)
            if remaining > 0:
                raise RuntimeError(
                    f"Order {order_id} partial fill: filled={filled}, remaining={remaining}"
                )
        elif status == "open":
            return order
        else:
            raise RuntimeError(f"Order {order_id} has unknown status {status}")
        return order

    def close_short_reduce_only(self, symbol: str, amount: float) -> dict:
        response = self.exchange.create_order(
            symbol,
            "market",
            "buy",
            amount,
            params={"reduceOnly": True},
        )
        order_id = response.get("id")
        if not order_id:
            raise RuntimeError("Exchange returned no close order ID")
        return self.verify_order(symbol, order_id)
