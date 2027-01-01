import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from datetime import datetime, timezone
import json

from .storage import connect_database, data_path
from .credentials import redact_sensitive_text


def market_scan_status(
    snapshot: dict,
    scan_interval_seconds: float,
    now: datetime | None = None,
    connectivity: dict | None = None,
) -> str:
    current_state = str((connectivity or {}).get("state") or "").upper()
    if current_state == "RECONNECTING":
        return "RECONNECTING"
    if current_state == "OFFLINE":
        return "OFFLINE"
    last_scan = snapshot.get("last_scan")
    if not last_scan:
        return "OFFLINE"
    try:
        scanned_at = datetime.fromisoformat(str(last_scan).replace("Z", "+00:00"))
        if scanned_at.tzinfo is None:
            scanned_at = scanned_at.astimezone()
        current = now or datetime.now().astimezone()
        age_seconds = (current - scanned_at).total_seconds()
    except (TypeError, ValueError):
        return "ERROR"
    if age_seconds < 0 or age_seconds > max(
        120.0,
        float(scan_interval_seconds) * 2.0,
    ):
        return "STALE DATA"
    if snapshot.get("scanner_status") == "ok":
        return "CONNECTED"
    if snapshot.get("scanner_status") == "error":
        return "OFFLINE"
    return "STALE DATA"


class RuntimeState:
    def __init__(self, path: str | Path | None = None):
        path = path or data_path("crypto_short_bot.db")
        self.lock = threading.RLock()
        self.connection = connect_database(path, check_same_thread=False)
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS runtime_control "
            "(id INTEGER PRIMARY KEY CHECK (id = 1), status TEXT NOT NULL)"
        )
        self.connection.execute(
            "INSERT OR IGNORE INTO runtime_control(id, status) VALUES (1, 'stopped')"
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS runtime_status "
            "(id INTEGER PRIMARY KEY CHECK (id = 1), bot_status TEXT, market_status TEXT, "
            "current_opportunity TEXT, rejection_reasons TEXT, updated_at TEXT)"
        )
        self.connection.execute(
            "INSERT OR IGNORE INTO runtime_status "
            "(id, bot_status, market_status, current_opportunity, rejection_reasons, updated_at) "
            "VALUES (1, 'stopped', 'unknown', 'none', '', datetime('now'))"
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS scan_snapshot "
            "(id INTEGER PRIMARY KEY CHECK (id = 1), last_scan TEXT, next_scan TEXT, "
            "top_losers TEXT, best_candidate TEXT, best_score REAL, "
            "no_trade_reason TEXT, scanner_status TEXT)"
        )
        self.connection.execute(
            "INSERT OR IGNORE INTO scan_snapshot "
            "(id, last_scan, next_scan, top_losers, best_candidate, best_score, "
            "no_trade_reason, scanner_status) VALUES (1, '', '', '[]', '', 0, '', 'not started')"
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS market_connectivity "
            "(id INTEGER PRIMARY KEY CHECK(id=1), state TEXT NOT NULL, "
            "last_success TEXT, last_error TEXT, updated_at TEXT NOT NULL)"
        )
        self.connection.execute(
            "INSERT OR IGNORE INTO market_connectivity "
            "(id,state,last_success,last_error,updated_at) "
            "VALUES (1,'OFFLINE',NULL,'No successful market scan recorded',datetime('now'))"
        )
        self.connection.commit()

    @contextmanager
    def _bounded_write(self):
        with self.lock:
            self.connection.execute("PRAGMA busy_timeout=500")
            try:
                yield
            finally:
                self.connection.execute("PRAGMA busy_timeout=30000")

    @staticmethod
    def _report_write_failure(operation: str, error: sqlite3.Error) -> None:
        print(
            f"Unable to persist runtime {operation}: "
            f"{type(error).__name__}: {redact_sensitive_text(error)}",
            flush=True,
        )

    def set_market_state(self, state: str, error: str = "") -> None:
        normalized = str(state).upper()
        if normalized not in {"CONNECTED", "RECONNECTING", "STALE DATA", "OFFLINE"}:
            raise ValueError("invalid market connectivity state")
        try:
            with self._bounded_write():
                self.connection.execute(
                    "UPDATE market_connectivity SET state=?, "
                    "last_success=CASE WHEN ?='CONNECTED' THEN datetime('now') ELSE last_success END, "
                    "last_error=?, updated_at=datetime('now') WHERE id=1",
                    (
                        normalized,
                        normalized,
                        redact_sensitive_text(error)[:500],
                    ),
                )
                self.connection.commit()
        except sqlite3.Error as exc:
            try:
                self.connection.rollback()
            except sqlite3.Error:
                pass
            self._report_write_failure("market connectivity", exc)

    def market_connectivity(self) -> dict:
        with self.lock:
            row = self.connection.execute(
                "SELECT state,last_success,last_error,updated_at "
                "FROM market_connectivity WHERE id=1"
            ).fetchone()
        if not row:
            return {"state": "OFFLINE", "last_success": None, "last_error": ""}
        return {
            "state": row[0],
            "last_success": row[1],
            "last_error": row[2],
            "updated_at": row[3],
        }

    def update_scan(
        self,
        candidates: list[dict],
        best_candidate: str = "",
        best_score: float = 0.0,
        no_trade_reason: str = "",
        scanner_status: str = "ok",
        next_scan: str = "",
    ) -> None:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        losers = [
            {
                "symbol": str(item["symbol"]),
                "change_24h_pct": float(item["change_24h_pct"]),
                "score": float(item.get("score", 0)),
                "reasons": list(item.get("reasons", [])),
            }
            for item in candidates[:10]
        ]
        try:
            with self._bounded_write():
                self.connection.execute(
                    "UPDATE scan_snapshot SET last_scan=?, next_scan=?, top_losers=?, "
                    "best_candidate=?, best_score=?, no_trade_reason=?, scanner_status=? WHERE id=1",
                    (
                        now,
                        next_scan,
                        json.dumps(losers),
                        best_candidate,
                        float(best_score),
                        no_trade_reason,
                        scanner_status,
                    ),
                )
                self.connection.commit()
        except sqlite3.Error as exc:
            try:
                self.connection.rollback()
            except sqlite3.Error:
                pass
            self._report_write_failure("scan snapshot", exc)

    def scan_snapshot(self) -> dict:
        with self.lock:
            row = self.connection.execute(
                "SELECT last_scan, next_scan, top_losers, best_candidate, best_score, "
                "no_trade_reason, scanner_status FROM scan_snapshot WHERE id=1"
            ).fetchone()
        if not row:
            return {}
        try:
            losers = json.loads(row[2] or "[]")
        except json.JSONDecodeError:
            losers = []
        return {
            "last_scan": row[0],
            "next_scan": row[1],
            "top_losers": losers,
            "best_candidate": row[3],
            "best_score": row[4],
            "no_trade_reason": row[5],
            "scanner_status": row[6],
        }

    def log_execution_error(self, error: str) -> None:
        safe_error = redact_sensitive_text(error)[:500]
        last_error: sqlite3.Error | None = None
        for attempt in range(3):
            try:
                with self._bounded_write():
                    self.connection.execute(
                        "CREATE TABLE IF NOT EXISTS execution_errors "
                        "(id INTEGER PRIMARY KEY AUTOINCREMENT, occurred_at TEXT, error TEXT)"
                    )
                    self.connection.execute(
                        "INSERT INTO execution_errors(occurred_at, error) VALUES (?, ?)",
                        (
                            datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                            safe_error,
                        ),
                    )
                    self.connection.execute(
                        "DELETE FROM execution_errors WHERE id NOT IN "
                        "(SELECT id FROM execution_errors ORDER BY id DESC LIMIT 20)"
                    )
                    self.connection.commit()
                return
            except sqlite3.Error as exc:
                last_error = exc
                try:
                    with self.lock:
                        self.connection.rollback()
                except sqlite3.Error:
                    pass
                if attempt < 2:
                    time.sleep(0.05 * (attempt + 1))
        if last_error is not None:
            print(
                f"Unable to persist execution error ({type(last_error).__name__}): "
                f"{safe_error}",
                flush=True,
            )

    def recent_execution_errors(self) -> list[str]:
        try:
            with self.lock:
                rows = self.connection.execute(
                    "SELECT occurred_at, error FROM execution_errors "
                    "ORDER BY id DESC LIMIT 20"
                ).fetchall()
            return [f"{row[0]}: {row[1]}" for row in rows]
        except sqlite3.Error:
            return []

    def set_status(self, status: str) -> None:
        if status not in {"running", "paused", "stopped", "error"}:
            raise ValueError("invalid runtime status")
        try:
            with self._bounded_write():
                self.connection.execute(
                    "UPDATE runtime_control SET status = ? WHERE id = 1",
                    (status,),
                )
                self.connection.commit()
        except sqlite3.Error as exc:
            try:
                self.connection.rollback()
            except sqlite3.Error:
                pass
            self._report_write_failure("engine status", exc)

    def get_status(self) -> str:
        with self.lock:
            row = self.connection.execute(
                "SELECT status FROM runtime_control WHERE id = 1"
            ).fetchone()
        return row[0] if row else "stopped"

    def update_status(
        self,
        bot_status: str,
        market_status: str,
        opportunity: str,
        rejection_reasons: str = "",
    ) -> None:
        try:
            with self._bounded_write():
                self.connection.execute(
                    "UPDATE runtime_status SET bot_status=?, market_status=?, "
                    "current_opportunity=?, rejection_reasons=?, "
                    "updated_at=datetime('now') WHERE id=1",
                    (
                        bot_status,
                        market_status,
                        redact_sensitive_text(opportunity),
                        redact_sensitive_text(rejection_reasons),
                    ),
                )
                self.connection.commit()
        except sqlite3.Error as exc:
            try:
                self.connection.rollback()
            except sqlite3.Error:
                pass
            self._report_write_failure("dashboard status", exc)

    def set_mode(self, mode: str) -> None:
        if mode not in {"paper", "controlled_live_test", "automatic_live"}:
            raise ValueError("invalid trading mode")
        with self.lock:
            self.connection.execute(
                "CREATE TABLE IF NOT EXISTS runtime_mode "
                "(id INTEGER PRIMARY KEY CHECK (id = 1), mode TEXT NOT NULL)"
            )
            self.connection.execute(
                "INSERT OR REPLACE INTO runtime_mode(id, mode) VALUES (1, ?)",
                (mode,),
            )
            self.connection.commit()

    def get_mode(self) -> str:
        try:
            with self.lock:
                row = self.connection.execute(
                    "SELECT mode FROM runtime_mode WHERE id=1"
                ).fetchone()
            return row[0] if row else "paper"
        except sqlite3.Error:
            return "paper"

    def dashboard_status(self) -> dict:
        with self.lock:
            row = self.connection.execute(
                "SELECT bot_status, market_status, current_opportunity, "
                "rejection_reasons, updated_at FROM runtime_status WHERE id=1"
            ).fetchone()
        if not row:
            return {}
        return {
            "bot_status": row[0],
            "market_status": row[1],
            "current_opportunity": row[2],
            "rejection_reasons": row[3],
            "updated_at": row[4],
        }

    def heartbeat_age_seconds(self, now: datetime | None = None) -> float | None:
        updated_at = self.dashboard_status().get("updated_at")
        if not updated_at:
            return None
        try:
            heartbeat = datetime.fromisoformat(
                str(updated_at).replace("Z", "+00:00")
            )
        except ValueError:
            return None
        if heartbeat.tzinfo is None:
            heartbeat = heartbeat.replace(tzinfo=timezone.utc)
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        return (current - heartbeat.astimezone(timezone.utc)).total_seconds()

    def reconcile_stale_engine(
        self,
        *,
        process_running: bool,
        stale_after_seconds: float,
        now: datetime | None = None,
    ) -> dict | None:
        if process_running or self.get_status() not in {"running", "paused"}:
            return None
        status = self.dashboard_status()
        if status.get("bot_status") not in {"running", "paused"}:
            return None
        age_seconds = self.heartbeat_age_seconds(now)
        if age_seconds is not None and age_seconds <= stale_after_seconds:
            return None

        last_heartbeat = status.get("updated_at") or "missing"
        age_text = (
            f"{age_seconds:.0f}s old"
            if age_seconds is not None
            else "missing or invalid"
        )
        message = (
            "No paper-engine process is running; stale heartbeat "
            f"({age_text}, last updated {last_heartbeat}). "
            "Trading state and positions were preserved."
        )
        self.set_status("stopped")
        self.update_status(
            "stopped",
            status.get("market_status") or "unknown",
            message,
            message,
        )
        return {
            "message": message,
            "last_heartbeat": status.get("updated_at"),
            "age_seconds": age_seconds,
        }
