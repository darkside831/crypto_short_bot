from __future__ import annotations

import atexit
import os
import signal
import subprocess
import sys
import threading

from .config import load_config
from .engine_process import _pid_is_running
from .exchange import ExchangeClient
from .market_pressure import MarketPressureResearch
from .runtime_state import RuntimeState
from .storage import DATA_DIR, PROJECT_ROOT, data_path


_LOCK_PATH = DATA_DIR / ".cloud-worker.lock"
_LIVE_SECRET_NAMES = (
    "CCXT_API_KEY",
    "CCXT_API_SECRET",
    "CCXT_API_PASSPHRASE",
    "BINGX_DEMO_API_KEY",
    "BINGX_DEMO_API_SECRET",
    "LIVE_TRADING_ACTIVATED",
    "CONTROLLED_LIVE_AUTH_TOKEN",
)


def _claim_lock() -> None:
    while True:
        try:
            fd = os.open(_LOCK_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "w", encoding="ascii") as lock_file:
                lock_file.write(str(os.getpid()))
            return
        except FileExistsError:
            try:
                owner = int(_LOCK_PATH.read_text(encoding="ascii").strip())
            except (OSError, ValueError):
                raise RuntimeError("cloud worker lock exists but is unreadable")
            if _pid_is_running(owner):
                raise RuntimeError(f"cloud worker already running as PID {owner}")
            try:
                _LOCK_PATH.unlink()
            except OSError as exc:
                raise RuntimeError("cannot remove stale cloud worker lock") from exc


def _release_lock() -> None:
    try:
        if int(_LOCK_PATH.read_text(encoding="ascii").strip()) == os.getpid():
            _LOCK_PATH.unlink(missing_ok=True)
    except (OSError, ValueError):
        return


def _public_environment() -> dict[str, str]:
    for name in _LIVE_SECRET_NAMES:
        os.environ.pop(name, None)
    os.environ["LIVE_TRADING_ACTIVATED"] = "0"
    environment = os.environ.copy()
    environment["CRYPTO_SHORT_BOT_DATA_DIR"] = str(DATA_DIR)
    return environment


def run() -> None:
    if os.name != "posix":
        raise RuntimeError("the persistent cloud worker is supported on Linux only")
    _claim_lock()
    atexit.register(_release_lock)
    environment = _public_environment()
    config = load_config()
    config["paper_trading"] = True
    config["live_trading_enabled"] = False

    exchange = ExchangeClient(
        config.get("exchange", "bingx"),
        market_cache_path=data_path("crypto_short_bot.db"),
        timeout_ms=int(config.get("exchange_request_timeout_ms", 6000)),
        max_retries=int(config.get("exchange_max_retries", 3)),
        retry_base_seconds=float(config.get("exchange_retry_base_seconds", 0.5)),
        retry_max_seconds=float(config.get("exchange_retry_max_seconds", 3.0)),
    )
    collector = MarketPressureResearch(
        config,
        exchange,
        store_path=data_path("market_pressure.db"),
        runtime_db_path=data_path("crypto_short_bot.db"),
    )
    stop_event = threading.Event()

    def request_stop(_signum, _frame) -> None:
        stop_event.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    child: subprocess.Popen | None = None
    runtime = RuntimeState(data_path("crypto_short_bot.db"))
    try:
        collector.start()
        child = subprocess.Popen(
            [sys.executable, "-m", "crypto_short_bot.main", "--paper"],
            cwd=PROJECT_ROOT,
            env=environment,
            stdin=subprocess.DEVNULL,
        )
        print(
            f"Cloud research worker started paper engine PID {child.pid}; "
            "live credentials removed and public data only.",
            flush=True,
        )
        while not stop_event.wait(5):
            return_code = child.poll()
            if return_code is not None:
                raise RuntimeError(
                    f"paper engine exited unexpectedly with status {return_code}"
                )
            if not collector._thread or not collector._thread.is_alive():
                print("Market-pressure collector exited; restarting collector thread.", flush=True)
                collector.start()
    finally:
        collector.stop()
        collector_thread = collector._thread
        if collector_thread:
            collector_thread.join(timeout=20)
        runtime.set_status("stopped")
        runtime.connection.close()
        if child is not None and child.poll() is None:
            try:
                child.wait(timeout=25)
            except subprocess.TimeoutExpired:
                child.terminate()
                try:
                    child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
        if not collector_thread or not collector_thread.is_alive():
            collector.store.connection.close()
        close_exchange = getattr(exchange.exchange, "close", None)
        if callable(close_exchange):
            close_exchange()


if __name__ == "__main__":
    run()
