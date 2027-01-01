import sqlite3
from pathlib import Path

from .storage import connect_database, data_path
from .exchange import ExchangeClient
from .order_manager import OrderManager


class LiveBroker:
    def __init__(
        self,
        exchange: ExchangeClient,
        path: str | Path | None = None,
    ):
        self.exchange = exchange
        self.orders = OrderManager(exchange)
        path = path or data_path("crypto_short_bot.db")
        self.connection = connect_database(path, check_same_thread=False)
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS live_position "
            "(id INTEGER PRIMARY KEY CHECK (id = 1), symbol TEXT, entry_price REAL, "
            "amount REAL, margin REAL, leverage INTEGER, emergency_order_id TEXT, "
            "trailing_order_id TEXT, trailing_active INTEGER, lowest_price REAL, "
            "trailing_native INTEGER DEFAULT 0)"
        )
        columns = {
            row[1]
            for row in self.connection.execute(
                "PRAGMA table_info(live_position)"
            ).fetchall()
        }
        if "trailing_native" not in columns:
            self.connection.execute(
                "ALTER TABLE live_position ADD COLUMN trailing_native INTEGER DEFAULT 0"
            )
        self.connection.commit()

    def synchronize(self) -> dict | None:
        positions = self.exchange.fetch_positions()
        open_positions = [
            position for position in positions
            if float(position.get("contracts") or 0) > 0
        ]
        unexpected_positions = [
            position for position in open_positions
            if str(position.get("side", "")).lower() != "short"
        ]
        if unexpected_positions:
            raise RuntimeError(
                "An open non-SHORT futures position exists; live entries are blocked"
            )
        short_positions = [
            position for position in open_positions
        ]
        if len(short_positions) > 1:
            raise RuntimeError("More than one live SHORT position exists")
        if not short_positions:
            self.connection.execute("DELETE FROM live_position WHERE id=1")
            self.connection.commit()
            return None

        position = short_positions[0]
        symbol = position["symbol"]
        contracts = abs(float(position.get("contracts") or position.get("size") or 0))
        entry = float(position.get("entryPrice") or position.get("entry") or 0)
        if contracts <= 0 or entry <= 0:
            raise RuntimeError("Live position synchronization returned incomplete data")
        local = self.connection.execute(
            "SELECT emergency_order_id, trailing_order_id, trailing_active, lowest_price, "
            "trailing_native "
            "FROM live_position WHERE id=1"
        ).fetchone()
        emergency_id = local[0] if local else None
        trailing_id = local[1] if local else None
        trailing_active = bool(local[2]) if local else False
        lowest = float(local[3]) if local and local[3] is not None else entry
        trailing_native = int(local[4]) if local else 0
        margin = abs(float(position.get("initialMargin") or position.get("collateral") or 0))
        leverage = int(abs(float(position.get("leverage") or 5)))
        if leverage != 5:
            raise RuntimeError("Live SHORT position is not using 5x leverage")
        margin_mode = str(
            position.get("marginMode")
            or position.get("marginModeEnum")
            or ""
        ).lower()
        if margin_mode and margin_mode not in {"isolated", "isolatedmargin"}:
            raise RuntimeError("Live SHORT position is not using isolated margin")
        self.connection.execute(
            "INSERT OR REPLACE INTO live_position "
            "(id, symbol, entry_price, amount, margin, leverage, emergency_order_id, "
            "trailing_order_id, trailing_active, lowest_price, trailing_native) "
            "VALUES (1, ?, ?, ?, ?, 5, ?, ?, ?, ?, ?)",
            (
                symbol,
                entry,
                contracts,
                margin,
                emergency_id,
                trailing_id,
                int(trailing_active),
                lowest,
                trailing_native,
            ),
        )
        self.connection.commit()
        return self.get_position()

    def get_position(self) -> dict | None:
        row = self.connection.execute(
            "SELECT symbol, entry_price, amount, margin, leverage, "
            "emergency_order_id, trailing_order_id, trailing_active, lowest_price, "
            "trailing_native "
            "FROM live_position WHERE id=1"
        ).fetchone()
        if not row:
            return None
        keys = (
            "symbol", "entry_price", "amount", "margin", "leverage",
            "emergency_order_id", "trailing_order_id", "trailing_active",
            "lowest_price", "trailing_native",
        )
        return dict(zip(keys, row))

    def open_short(
        self,
        symbol: str,
        margin: float,
        emergency_stop_gross_roi_pct: float,
        *,
        sizing_options: dict | None = None,
    ) -> dict:
        existing = self.get_position()
        if not existing:
            existing = self.synchronize()
        if existing:
            raise RuntimeError("A live SHORT position already exists")
        open_orders = self.exchange.fetch_open_orders(symbol)
        if open_orders:
            raise RuntimeError("An entry or exit order already exists")
        self.exchange.set_isolated_leverage(symbol, 5)
        if sizing_options:
            estimate = self.exchange.estimate_short_size(
                symbol,
                margin,
                5,
                **sizing_options,
            )
            if (
                not estimate["meets_minimums"]
                or not estimate["within_budget"]
                or not estimate["within_margin_limit"]
            ):
                raise RuntimeError(
                    "Controlled order fails exchange minimums, budget, or margin cap"
                )
            amount = float(estimate["amount"])
            margin = float(estimate["initial_margin"])
        else:
            amount = self.exchange.amount_for_margin(symbol, margin)
        ticker = self.exchange.exchange.fetch_ticker(symbol)
        estimated_entry = float(ticker["last"])
        try:
            entry_order = self.orders.open_short_with_attached_stop(
                symbol,
                amount,
                estimated_entry,
                emergency_stop_gross_roi_pct,
                5,
            )
        except Exception as entry_error:
            try:
                synchronized = self.synchronize()
                if synchronized:
                    return synchronized
            except Exception:
                pass
            raise RuntimeError(
                f"Entry result unknown; duplicate entry was blocked pending synchronization: {entry_error}"
            ) from entry_error
        entry_price = float(entry_order.get("average") or entry_order.get("price") or 0)
        if entry_price <= 0:
            raise RuntimeError("Entry fill price could not be verified")
        emergency_move = emergency_stop_gross_roi_pct / (100.0 * 5.0)
        emergency_stop = entry_price * (1.0 + emergency_move)
        emergency_id = None
        for open_order in self.exchange.fetch_open_orders(symbol):
            side = str(open_order.get("side", "")).lower()
            reduce_only = bool(
                open_order.get("reduceOnly")
                or open_order.get("params", {}).get("reduceOnly")
            )
            status = str(open_order.get("status", "")).lower()
            if side == "buy" and reduce_only and status in {"open", "active"}:
                emergency_id = str(open_order.get("id"))
                break
        if not emergency_id:
            try:
                emergency_order = self.orders.place_emergency_buy_stop(
                    symbol,
                    amount,
                    emergency_stop,
                )
                emergency_id = emergency_order.get("id")
            except Exception as stop_error:
                try:
                    self.orders.close_short_reduce_only(symbol, amount)
                except Exception:
                    pass
                raise RuntimeError(
                    f"Protective stop rejected or unknown; position close was attempted: {stop_error}"
                ) from stop_error
        if not emergency_id:
            try:
                self.orders.close_short_reduce_only(symbol, amount)
            except Exception:
                pass
            raise RuntimeError("Emergency stop was not confirmed")
        self.connection.execute(
            "INSERT OR REPLACE INTO live_position "
            "(id, symbol, entry_price, amount, margin, leverage, "
            "emergency_order_id, trailing_order_id, trailing_active, lowest_price) "
            "VALUES (1, ?, ?, ?, ?, 5, ?, NULL, 0, ?)",
            (
                symbol,
                entry_price,
                amount,
                margin,
                emergency_id,
                entry_price,
            ),
        )
        self.connection.commit()
        return self.get_position()

    def verify_emergency_stop(self, symbol: str) -> bool:
        position = self.get_position()
        if not position or not position["emergency_order_id"]:
            return False
        for order in self.exchange.fetch_open_orders(symbol):
            if str(order.get("id")) == str(position["emergency_order_id"]):
                status = str(order.get("status", "")).lower()
                reduce_only = bool(
                    order.get("reduceOnly")
                    or order.get("params", {}).get("reduceOnly")
                )
                side = str(order.get("side", "")).lower()
                return (
                    status in {"open", "active"}
                    and reduce_only
                    and side == "buy"
                )
        return False

    def activate_trailing(
        self,
        activation_gross_roi_pct: float,
        trailing_distance_pct: float,
    ) -> dict | None:
        position = self.get_position()
        if not position:
            return position
        if position["trailing_active"]:
            return self.update_trailing(trailing_distance_pct)
        ticker = self.exchange.exchange.fetch_ticker(position["symbol"])
        current = float(ticker["last"])
        entry = float(position["entry_price"])
        roi = ((entry - current) / entry) * 5.0 * 100.0
        if roi < activation_gross_roi_pct:
            return position
        try:
            trailing_order = self.orders.place_reduce_only_buy_trailing(
                position["symbol"],
                float(position["amount"]),
                activation_gross_roi_pct,
                trailing_distance_pct,
                entry,
                5,
            )
            trailing_native = 1
        except Exception:
            trailing_native = 0
            trailing_stop = current * (1.0 + trailing_distance_pct / 100.0)
            try:
                trailing_order = self.orders.place_emergency_buy_stop(
                    position["symbol"],
                    float(position["amount"]),
                    trailing_stop,
                )
            except Exception as exc:
                raise RuntimeError(
                    f"Could not activate exchange-side trailing protection: {exc}"
                ) from exc
        trailing_id = trailing_order.get("id")
        self.connection.execute(
            "UPDATE live_position SET trailing_active=1, trailing_order_id=?, "
            "lowest_price=?, trailing_native=? WHERE id=1",
            (
                trailing_id,
                min(float(position["lowest_price"]), current),
                trailing_native,
            ),
        )
        self.connection.commit()
        return self.get_position()

    def update_trailing(self, trailing_distance_pct: float) -> dict | None:
        position = self.get_position()
        if not position or not position["trailing_active"]:
            return position
        ticker = self.exchange.exchange.fetch_ticker(position["symbol"])
        current = float(ticker["last"])
        lowest = float(position["lowest_price"])
        row = self.connection.execute(
            "SELECT trailing_native FROM live_position WHERE id=1"
        ).fetchone()
        trailing_native = bool(row and row[0])
        if current >= lowest:
            if trailing_native:
                return position
            return position
        self.connection.execute(
            "UPDATE live_position SET lowest_price=? WHERE id=1",
            (current,),
        )
        self.connection.commit()
        if trailing_native:
            return self.get_position()

        new_stop = current * (1.0 + trailing_distance_pct / 100.0)
        old_order_id = position["trailing_order_id"]
        new_order = self.orders.place_emergency_buy_stop(
            position["symbol"],
            float(position["amount"]),
            new_stop,
        )
        new_order_id = new_order.get("id")
        if old_order_id and str(old_order_id) != str(new_order_id):
            try:
                self.orders.cancel_order(str(old_order_id), position["symbol"])
            except Exception as exc:
                raise RuntimeError(
                    f"New trailing stop is open, but obsolete stop could not be cancelled: {exc}"
                ) from exc
        self.connection.execute(
            "UPDATE live_position SET trailing_order_id=?, lowest_price=? WHERE id=1",
            (new_order_id, current),
        )
        self.connection.commit()
        return self.get_position()

    def manual_close(self) -> dict:
        position = self.get_position()
        if not position:
            raise RuntimeError("No live position to close")
        return self.orders.close_short_reduce_only(
            position["symbol"],
            float(position["amount"]),
        )
