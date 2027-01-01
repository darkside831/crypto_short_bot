from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .exchange import ExchangeClient
from .github_plus5_config import validate_plus5_strategy_freeze
from .market_pressure import (
    HIGH_RVOL_FALLING_5M_DEFINITION,
    MarketPressureResearch,
    MarketPressureStore,
)


_CREDENTIAL_ENV_NAMES = (
    "CCXT_API_KEY",
    "CCXT_API_SECRET",
    "CCXT_API_PASSPHRASE",
    "BINGX_DEMO_API_KEY",
    "BINGX_DEMO_API_SECRET",
    "LIVE_TRADING_ACTIVATED",
    "CONTROLLED_LIVE_AUTH_TOKEN",
)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for block in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def load_frozen_config(path: str | Path) -> dict[str, Any]:
    config = json.loads(Path(path).read_text(encoding="utf-8"))
    allowed = {
        "exchange",
        "minimum_entry_score",
        "paper_slippage_bps",
        "paper_taker_fee_rate",
        "hypothesis_freeze",
        "plus5_strategy_freeze",
    }
    required = allowed - {"plus5_strategy_freeze"}
    if not required <= set(config) or not set(config) <= allowed:
        raise ValueError("research config contains unsupported fields")
    if config["exchange"] != "bingx":
        raise ValueError("the scheduled worker is restricted to public BingX data")
    definition = config["hypothesis_freeze"].get("definition")
    if definition != HIGH_RVOL_FALLING_5M_DEFINITION:
        raise ValueError("frozen hypothesis definition does not match the collector")
    relevant = {
        "exchange": config["exchange"],
        "paper_taker_fee_rate": config["paper_taker_fee_rate"],
        "paper_slippage_bps": config["paper_slippage_bps"],
        "minimum_entry_score": config["minimum_entry_score"],
        "high_rvol": definition,
    }
    config_hash = hashlib.sha256(
        json.dumps(relevant, sort_keys=True, allow_nan=False).encode("utf-8")
    ).hexdigest()
    freeze = config["hypothesis_freeze"]
    if freeze.get("name") != HIGH_RVOL_FALLING_5M_DEFINITION["name"]:
        raise ValueError("frozen hypothesis name does not match")
    if freeze.get("hypothesis") != HIGH_RVOL_FALLING_5M_DEFINITION["hypothesis"]:
        raise ValueError("frozen hypothesis text does not match")
    if freeze.get("config_hash") != config_hash:
        raise ValueError("frozen hypothesis configuration hash does not match")
    if not isinstance(freeze.get("frozen_at_ms"), int) or not freeze.get("frozen_at"):
        raise ValueError("frozen hypothesis timestamp is invalid")
    if "plus5_strategy_freeze" in config:
        validate_plus5_strategy_freeze(config)
    return config


def _freeze_record(config: dict[str, Any]) -> dict[str, Any]:
    freeze = config["hypothesis_freeze"]
    return {
        "name": freeze["name"],
        "hypothesis": freeze["hypothesis"],
        "definition": freeze["definition"],
        "config_hash": freeze["config_hash"],
        "frozen_at": freeze["frozen_at"],
        "frozen_at_ms": freeze["frozen_at_ms"],
    }


def _seed_or_verify_freeze(
    store: MarketPressureStore,
    config: dict[str, Any],
) -> dict[str, Any]:
    expected = _freeze_record(config)
    existing = store.hypothesis_freeze()
    if existing is None:
        definition_json = json.dumps(
            expected["definition"], sort_keys=True, allow_nan=False
        )
        with store.lock, store.connection:
            store.connection.execute(
                "INSERT INTO research_hypothesis_freezes "
                "(name,hypothesis,definition_json,config_hash,frozen_at,frozen_at_ms) "
                "VALUES(?,?,?,?,?,?)",
                (
                    expected["name"],
                    expected["hypothesis"],
                    definition_json,
                    expected["config_hash"],
                    expected["frozen_at"],
                    expected["frozen_at_ms"],
                ),
            )
        existing = store.hypothesis_freeze()
    if existing != expected:
        raise ValueError(
            "persisted frozen hypothesis differs from deploy/github/frozen_config.json"
        )
    return expected


def _public_only_environment() -> None:
    for name in _CREDENTIAL_ENV_NAMES:
        os.environ.pop(name, None)
    os.environ["LIVE_TRADING_ACTIVATED"] = "0"


def write_snapshot_manifest(
    data_dir: Path,
    *,
    config: dict[str, Any],
    collection: dict[str, Any],
) -> Path:
    database_path = data_dir / "market_pressure.db"
    if not database_path.is_file():
        raise FileNotFoundError("research database was not created")
    manifest = {
        "snapshot_id": (
            datetime.now(timezone.utc).strftime("research-%Y%m%dT%H%M%SZ-")
            + uuid.uuid4().hex[:8]
        ),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source": "BingX public market data",
        "database": {
            "file": database_path.name,
            "size_bytes": database_path.stat().st_size,
            "sha256": _sha256(database_path),
        },
        "hypothesis_freeze": _freeze_record(config),
        "collection": collection,
    }
    previous_path = data_dir / "snapshot_manifest.json"
    previous_plus5_db = data_dir / "strategy_plus5_cloud.db"
    if previous_path.is_file() and previous_plus5_db.is_file():
        previous_manifest = json.loads(
            previous_path.read_text(encoding="utf-8")
        )
        frozen_plus5 = config.get("plus5_strategy_freeze", {})
        previous_plus5_freeze = previous_manifest.get("plus5_strategy_freeze")
        if (
            previous_plus5_freeze
            and previous_plus5_freeze.get("config_hash")
            == frozen_plus5.get("config_hash")
        ):
            manifest["plus5_strategy_freeze"] = previous_plus5_freeze
            manifest["plus5_database"] = {
                "file": previous_plus5_db.name,
                "size_bytes": previous_plus5_db.stat().st_size,
                "sha256": _sha256(previous_plus5_db),
                "config_hash": frozen_plus5["config_hash"],
            }
            if "plus5_simulation" in previous_manifest:
                manifest["plus5_simulation"] = previous_manifest[
                    "plus5_simulation"
                ]
    path = data_dir / "snapshot_manifest.json"
    path.write_text(
        json.dumps(manifest, sort_keys=True, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    return path


def run_once(
    *,
    data_dir: str | Path,
    frozen_config_path: str | Path,
    exchange: Any | None = None,
) -> dict[str, Any]:
    destination = Path(data_dir).expanduser().resolve()
    destination.mkdir(parents=True, exist_ok=True)
    config = load_frozen_config(frozen_config_path)
    _public_only_environment()
    store: MarketPressureStore | None = None
    own_exchange = exchange is None
    summary: dict[str, Any] = {
        "state": "OFFLINE",
        "observations": 0,
        "errors": [],
        "recovered_outcomes": 0,
        "failed_recoveries": 0,
    }
    try:
        store = MarketPressureStore(destination / "market_pressure.db")
        _seed_or_verify_freeze(store, config)
        if exchange is None:
            exchange = ExchangeClient(
                "bingx",
                market_cache_path=destination / "market-cache.db",
                timeout_ms=8000,
                max_retries=3,
                retry_base_seconds=0.5,
                retry_max_seconds=3.0,
            )
        runtime_db_path = destination / "research-runtime.db"
        collector = MarketPressureResearch(
            config,
            exchange,
            store=store,
            runtime_db_path=runtime_db_path,
        )
        result = collector.collect_full_snapshot()
        if result.get("state") == "BUSY":
            raise RuntimeError("collector cycle was already active")
        summary.update(
            state=str(result.get("state", "UNKNOWN")),
            observations=int(result.get("observations", 0)),
            errors=[str(error) for error in result.get("errors", [])],
        )
        try:
            recovery = collector.recover_missed_outcomes(int(time.time() * 1000))
            summary["recovered_outcomes"] = int(recovery.get("recovered", 0))
            summary["failed_recoveries"] = int(recovery.get("failed", 0))
        except Exception as exc:
            summary["errors"].append(f"Outcome recovery: {type(exc).__name__}")
            summary["state"] = "STALE DATA"
        if summary["state"] not in {"CONNECTED", "STALE DATA"}:
            summary["errors"].append("BingX collection did not complete successfully")
        return summary
    except Exception as exc:
        summary["errors"].append(f"{type(exc).__name__}: {exc}")
        return summary
    finally:
        if store is not None:
            try:
                store.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                store.connection.close()
        if own_exchange and exchange is not None:
            close = getattr(exchange.exchange, "close", None)
            if callable(close):
                close()
        try:
            write_snapshot_manifest(
                destination,
                config=config,
                collection=summary,
            )
        except FileNotFoundError:
            pass


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Collect one paperless BingX market-pressure research snapshot."
    )
    parser.add_argument("--data-dir", required=True)
    parser.add_argument(
        "--frozen-config",
        default=str(
            Path(__file__).resolve().parents[1]
            / "deploy"
            / "github"
            / "frozen_config.json"
        ),
    )
    args = parser.parse_args()
    summary = run_once(
        data_dir=args.data_dir,
        frozen_config_path=args.frozen_config,
    )
    print(json.dumps(summary, sort_keys=True))
    data_dir = Path(args.data_dir).expanduser().resolve()
    manifest_path = data_dir / "snapshot_manifest.json"
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        summary_path = os.getenv("GITHUB_STEP_SUMMARY")
        if summary_path:
            with Path(summary_path).open("a", encoding="utf-8") as summary_file:
                summary_file.write(
                    "## BingX research collection\n\n"
                    f"- State: **{summary['state']}**\n"
                    f"- Observations: {summary['observations']}\n"
                    f"- Recovered outcomes: {summary['recovered_outcomes']}\n"
                    f"- Failed recovery attempts: {summary['failed_recoveries']}\n"
                    f"- Snapshot: `{manifest['snapshot_id']}`\n"
                )
                if summary["errors"]:
                    summary_file.write(
                        "\nCollection notes:\n"
                        + "\n".join(f"- {error}" for error in summary["errors"])
                        + "\n"
                    )
    if summary["state"] != "CONNECTED":
        sys.exit(1)


if __name__ == "__main__":
    main()
