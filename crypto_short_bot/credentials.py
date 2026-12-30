from __future__ import annotations

import os


_CREDENTIAL_ENV_VARS = (
    "CCXT_API_SECRET",
    "CCXT_API_KEY",
    "BINGX_DEMO_API_SECRET",
    "BINGX_DEMO_API_KEY",
)


def apply_mainnet_credentials(api_key: str, api_secret: str) -> None:
    key = api_key.strip()
    secret = api_secret.strip()
    if not key or not secret:
        raise ValueError("Both Mainnet API credentials are required")
    os.environ["CCXT_API_KEY"] = key
    os.environ["CCXT_API_SECRET"] = secret


def clear_mainnet_credentials() -> None:
    os.environ.pop("CCXT_API_KEY", None)
    os.environ.pop("CCXT_API_SECRET", None)


def redact_sensitive_text(value: object) -> str:
    text = str(value)
    secrets = sorted(
        (os.getenv(name) for name in _CREDENTIAL_ENV_VARS if os.getenv(name)),
        key=len,
        reverse=True,
    )
    for secret in secrets:
        text = text.replace(secret, "[REDACTED]")
    return text
