import os

from crypto_short_bot.credentials import (
    apply_mainnet_credentials,
    clear_mainnet_credentials,
    redact_sensitive_text,
)
from crypto_short_bot.runtime_state import RuntimeState


def test_sensitive_values_are_redacted_from_runtime_errors(tmp_path, monkeypatch):
    monkeypatch.setenv("CCXT_API_KEY", "mainnet-key-secret")
    monkeypatch.setenv("CCXT_API_SECRET", "private-secret-value")
    runtime = RuntimeState(tmp_path / "runtime.db")

    runtime.log_execution_error(
        "request failed: mainnet-key-secret private-secret-value"
    )
    runtime.update_status(
        "error",
        "paper",
        "failed",
        "private-secret-value",
    )

    error_text = " ".join(runtime.recent_execution_errors())
    status_text = " ".join(runtime.dashboard_status().values())
    assert "mainnet-key-secret" not in error_text
    assert "private-secret-value" not in error_text
    assert "private-secret-value" not in status_text
    runtime.connection.close()


def test_sensitive_values_can_be_redacted_from_dashboard_errors(monkeypatch):
    monkeypatch.setenv("CCXT_API_SECRET", "never-print-this")

    assert redact_sensitive_text("failed never-print-this") == "failed [REDACTED]"


def test_mainnet_credentials_are_applied_to_process_memory_only(monkeypatch):
    monkeypatch.delenv("CCXT_API_KEY", raising=False)
    monkeypatch.delenv("CCXT_API_SECRET", raising=False)

    apply_mainnet_credentials(" key-value ", " secret-value ")

    assert os.environ["CCXT_API_KEY"] == "key-value"
    assert os.environ["CCXT_API_SECRET"] == "secret-value"
    clear_mainnet_credentials()
    assert "CCXT_API_KEY" not in os.environ
    assert "CCXT_API_SECRET" not in os.environ
