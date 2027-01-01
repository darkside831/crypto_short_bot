from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable
from zoneinfo import ZoneInfo

import pandas as pd

from .storage import connect_read_only_database


_INDIA_TIMEZONE = ZoneInfo("Asia/Kolkata")


def _format_cloud_timestamp(value: str | None) -> tuple[str | None, str | None]:
    if not value:
        return None, None
    try:
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None, None
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    utc_value = timestamp.astimezone(timezone.utc)
    ist_value = timestamp.astimezone(_INDIA_TIMEZONE)
    return (
        utc_value.strftime("%Y-%m-%d %H:%M:%S UTC"),
        ist_value.strftime("%Y-%m-%d %H:%M:%S IST"),
    )


def cloud_plus5_dashboard_data(
    cache_dir: str | Path | None = None,
) -> dict | None:
    from .github_plus5_store import read_cloud_plus5_metrics
    from .github_research_store import (
        list_imported_snapshots,
        verify_snapshot,
    )

    root = Path(
        cache_dir
        or os.getenv(
            "CRYPTO_SHORT_BOT_GITHUB_SNAPSHOT_DIR",
            Path.home() / ".crypto-short-bot" / "github-research",
        )
    ).expanduser().resolve()
    sync_path = root / "latest_cloud_plus5_sync.json"
    sync_metadata = {}
    if sync_path.is_file():
        try:
            sync_metadata = json.loads(sync_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            sync_metadata = {}
    snapshot_id = sync_metadata.get("snapshot_id")
    snapshot_directory = root / str(snapshot_id) if snapshot_id else None
    if snapshot_directory and snapshot_directory.is_dir():
        try:
            manifest = verify_snapshot(snapshot_directory)
        except (OSError, ValueError, TypeError, sqlite3.Error):
            manifest = None
        if manifest and manifest.get("plus5_database"):
            snapshot = {
                "snapshot_id": manifest["snapshot_id"],
                "plus5_path": snapshot_directory / "strategy_plus5_cloud.db",
                "manifest": manifest,
            }
        else:
            snapshot = None
    else:
        snapshot = None
    if snapshot is None:
        snapshots = [
            item
            for item in list_imported_snapshots(root)
            if item.get("plus5_path") is not None
        ]
        if not snapshots:
            return None
        snapshot = snapshots[0]
        manifest = snapshot["manifest"]
    sync_timestamp = sync_metadata.get("synced_at") if (
        sync_metadata.get("snapshot_id") == snapshot["snapshot_id"]
    ) else None
    snapshot_utc, snapshot_ist = _format_cloud_timestamp(
        str(manifest.get("created_at") or "")
    )
    sync_utc, sync_ist = _format_cloud_timestamp(sync_timestamp)
    return {
        "snapshot_id": snapshot["snapshot_id"],
        "snapshot_at_utc": snapshot_utc,
        "snapshot_at_ist": snapshot_ist,
        "synced_at_utc": sync_utc,
        "synced_at_ist": sync_ist,
        "metrics": read_cloud_plus5_metrics(snapshot["plus5_path"]),
    }


def _read_only_database(path: str | Path) -> sqlite3.Connection | None:
    resolved = Path(path)
    if not resolved.is_file():
        return None
    connection = connect_read_only_database(resolved)
    connection.row_factory = sqlite3.Row
    return connection


def table_columns(connection: sqlite3.Connection, table: str) -> set[str]:
    exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    if not exists:
        return set()
    return {
        str(row["name"])
        for row in connection.execute(f"PRAGMA table_info({table})")
    }


def realized_pnl_curve(
    path: str | Path,
    *,
    starting_value: float = 0.0,
) -> pd.DataFrame:
    connection = _read_only_database(path)
    if connection is None:
        return pd.DataFrame(columns=["closed_at", "realized_pnl", "cumulative_pnl"])
    try:
        columns = table_columns(connection, "trades")
        if "closed_at" not in columns or "net_pnl" not in columns:
            return pd.DataFrame(columns=["closed_at", "realized_pnl", "cumulative_pnl"])
        rows = connection.execute(
            "SELECT closed_at,net_pnl FROM trades "
            "WHERE net_pnl IS NOT NULL "
            "ORDER BY closed_at,rowid"
        ).fetchall()
    finally:
        connection.close()

    points = [{"closed_at": None, "realized_pnl": 0.0,
               "cumulative_pnl": float(starting_value)}]
    cumulative = float(starting_value)
    for row in rows:
        pnl = float(row["net_pnl"])
        cumulative += pnl
        points.append({
            "closed_at": str(row["closed_at"]),
            "realized_pnl": pnl,
            "cumulative_pnl": cumulative,
        })
    frame = pd.DataFrame(points)
    if frame["closed_at"].notna().any():
        frame["closed_at"] = pd.to_datetime(frame["closed_at"], utc=True, errors="coerce")
    return frame


def forward_portfolio_trade_data(path: str | Path) -> pd.DataFrame:
    connection = _read_only_database(path)
    if connection is None:
        return pd.DataFrame()
    try:
        columns = table_columns(connection, "trades")
        if not {"closed_at", "symbol", "net_pnl"} <= columns:
            return pd.DataFrame()
        available = [
            name for name in (
                "closed_at", "symbol", "net_pnl", "gross_pnl",
                "estimated_entry_fee", "estimated_exit_fee",
                "estimated_slippage", "estimated_funding",
                "estimated_expenses", "known_trading_pnl",
                "accounting_status", "funding_status", "entry",
                "exit", "entry_at", "exit_reason", "stop_trigger_price",
            )
            if name in columns
        ]
        if not available:
            return pd.DataFrame()
        rows = connection.execute(
            f"SELECT {','.join(available)} FROM trades ORDER BY closed_at,rowid"
        ).fetchall()
    finally:
        connection.close()
    frame = pd.DataFrame([dict(row) for row in rows])
    if not frame.empty and "closed_at" in frame:
        frame["closed_at"] = pd.to_datetime(frame["closed_at"], utc=True, errors="coerce")
    if not frame.empty and "entry_at" in frame:
        frame["entry_at"] = pd.to_datetime(frame["entry_at"], utc=True, errors="coerce")
    return frame


def candle_data(path: str | Path, symbol: str, timeframe: str = "15m") -> pd.DataFrame:
    connection = _read_only_database(path)
    if connection is None:
        return pd.DataFrame()
    try:
        columns = table_columns(connection, "historical_ohlcv")
        if not columns:
            return pd.DataFrame()
        rows = connection.execute(
            "SELECT timestamp,open,high,low,close,volume "
            "FROM historical_ohlcv "
            "WHERE symbol=? AND timeframe=? "
            "ORDER BY timestamp",
            (symbol, timeframe),
        ).fetchall()
    finally:
        connection.close()
    frame = pd.DataFrame(
        [dict(row) for row in rows],
        columns=["timestamp", "open", "high", "low", "close", "volume"],
    )
    if not frame.empty:
        frame["timestamp"] = pd.to_datetime(frame["timestamp"], unit="ms", utc=True)
    return frame


def available_candles(path: str | Path, timeframe: str = "15m") -> list[str]:
    connection = _read_only_database(path)
    if connection is None:
        return []
    try:
        columns = table_columns(connection, "historical_ohlcv")
        if not columns:
            return []
        rows = connection.execute(
            "SELECT DISTINCT symbol FROM historical_ohlcv "
            "WHERE timeframe=? ORDER BY symbol",
            (timeframe,),
        ).fetchall()
    finally:
        connection.close()
    return [str(row["symbol"]) for row in rows]


def rejection_reasons(path: str | Path, table: str) -> pd.DataFrame:
    connection = _read_only_database(path)
    if connection is None:
        return pd.DataFrame(columns=["reason", "count"])
    try:
        if table == "forward_observations":
            columns = table_columns(connection, table)
            if "reasons" not in columns:
                return pd.DataFrame(columns=["reason", "count"])
            rows = connection.execute(
                f"SELECT reasons FROM {table} "
                "WHERE qualified=0 AND reasons IS NOT NULL"
            ).fetchall()
        elif table == "strategy_signals":
            columns = table_columns(connection, table)
            if "reasons_json" not in columns:
                return pd.DataFrame(columns=["reason", "count"])
            rows = connection.execute(
                f"SELECT reasons_json AS reasons FROM {table} "
                "WHERE qualified=0"
            ).fetchall()
        else:
            return pd.DataFrame(columns=["reason", "count"])
    finally:
        connection.close()

    reasons: list[str] = []
    for row in rows:
        raw = str(row["reasons"] or "")
        try:
            values = json.loads(raw)
        except json.JSONDecodeError:
            values = [raw] if raw else []
        if isinstance(values, list):
            reasons.extend(str(value) for value in values if str(value).strip())
        elif raw:
            reasons.append(raw)
    if not reasons:
        return pd.DataFrame(columns=["reason", "count"])
    frame = pd.DataFrame({"reason": reasons})
    return frame.groupby("reason", as_index=False).size().rename(columns={"size": "count"}).sort_values("count", ascending=False)


def portfolio_signal_counts(path: str | Path, *, research: bool = False) -> dict[str, int]:
    connection = _read_only_database(path)
    if connection is None:
        return {"detected": 0, "qualified": 0, "accepted": 0, "rejected": 0}
    try:
        if research:
            columns = table_columns(connection, "strategy_signals")
            if not columns:
                counts = (0, 0, 0)
            else:
                detected = connection.execute(
                    "SELECT COUNT(*) FROM strategy_signals"
                ).fetchone()[0]
                qualified = connection.execute(
                    "SELECT COALESCE(SUM(qualified),0) FROM strategy_signals"
                ).fetchone()[0]
                accepted = connection.execute(
                    "SELECT COUNT(*) FROM strategy_signals "
                    "WHERE disposition='OPENED_PAPER'"
                ).fetchone()[0]
                counts = (detected, qualified, accepted)
        else:
            columns = table_columns(connection, "forward_observations")
            if not columns:
                counts = (0, 0, 0)
            else:
                detected = connection.execute(
                    "SELECT COUNT(*) FROM forward_observations"
                ).fetchone()[0]
                qualified = connection.execute(
                    "SELECT COALESCE(SUM(qualified),0) FROM forward_observations"
                ).fetchone()[0]
                accepted_columns = table_columns(connection, "forward_scan_decisions")
                accepted = (
                    connection.execute(
                        "SELECT COALESCE(SUM(entries_approved),0) "
                        "FROM forward_scan_decisions"
                    ).fetchone()[0]
                    if "entries_approved" in accepted_columns
                    else 0
                )
                counts = (detected, qualified, accepted)
    finally:
        connection.close()
    detected, qualified, accepted = counts
    rejected = max(0, int(detected) - int(accepted))
    return {
        "detected": int(detected),
        "qualified": int(qualified),
        "accepted": int(accepted),
        "rejected": rejected,
    }
