from __future__ import annotations

import sqlite3
from pathlib import Path

from .storage import data_path
from .strategy_comparison import VARIANTS


def validated_variants(report: dict | None) -> list[str]:
    if not report:
        return []
    strategies = report.get("strategies", {})
    if any(
        strategy not in strategies
        or strategies[strategy].get("out_of_sample", {}).get("completed_trades", 0) < 30
        or not strategies[strategy].get("out_of_sample", {}).get(
            "funding_data_complete", False
        )
        for strategy in VARIANTS
    ):
        return []
    metrics = {
        strategy: strategies[strategy]["out_of_sample"]
        for strategy in VARIANTS
    }
    differences = report.get("daily_difference_bootstrap", {})
    eligible = []
    for candidate in VARIANTS:
        beats_all = True
        for other in VARIANTS:
            if candidate == other:
                continue
            key = (
                f"{candidate} vs {other}"
                if VARIANTS.index(candidate) < VARIANTS.index(other)
                else f"{other} vs {candidate}"
            )
            result = differences.get(key, {})
            interval = result.get("ci_95")
            if not interval:
                beats_all = False
                break
            lower_bound = (
                interval[0]
                if VARIANTS.index(candidate) < VARIANTS.index(other)
                else -interval[1]
            )
            if lower_bound <= 0:
                beats_all = False
                break
        if (
            beats_all
            and metrics[candidate]["net_pnl"] > 0
            and report.get("verdict")
            == f"{candidate} PASSED COMPARATIVE VALIDATION"
        ):
            eligible.append(candidate)
    return eligible


def save_selected_variant(
    variant: str,
    report: dict,
    database: str | Path | None = None,
) -> None:
    database = database or data_path("crypto_short_bot.db")
    if variant not in validated_variants(report):
        raise ValueError(
            "The selected variant has not passed the out-of-sample validation gates"
        )
    connection = sqlite3.connect(str(database), timeout=30)
    try:
        connection.execute("PRAGMA busy_timeout=30000")
        connection.execute(
            "CREATE TABLE IF NOT EXISTS controlled_live_strategy_selection "
            "(id INTEGER PRIMARY KEY CHECK(id=1), variant TEXT NOT NULL, "
            "report_created_at TEXT NOT NULL, selected_at TEXT NOT NULL "
            "DEFAULT (datetime('now')))"
        )
        connection.execute(
            "INSERT INTO controlled_live_strategy_selection "
            "(id,variant,report_created_at,selected_at) VALUES (1,?,?,datetime('now')) "
            "ON CONFLICT(id) DO UPDATE SET variant=excluded.variant, "
            "report_created_at=excluded.report_created_at, "
            "selected_at=excluded.selected_at",
            (variant, str(report.get("created_at") or "")),
        )
        connection.commit()
    finally:
        connection.close()


def selected_variant(
    report: dict | None,
    database: str | Path | None = None,
) -> str | None:
    database = database or data_path("crypto_short_bot.db")
    if not report or not Path(database).exists():
        return None
    try:
        connection = sqlite3.connect(
            f"file:{Path(database).resolve().as_posix()}?mode=ro",
            uri=True,
            timeout=10,
        )
        try:
            row = connection.execute(
                "SELECT variant,report_created_at "
                "FROM controlled_live_strategy_selection WHERE id=1"
            ).fetchone()
        finally:
            connection.close()
    except sqlite3.Error:
        return None
    if not row or str(row[1]) != str(report.get("created_at") or ""):
        return None
    if row[0] not in validated_variants(report):
        return None
    return str(row[0])
