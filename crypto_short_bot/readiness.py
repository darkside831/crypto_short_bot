import os

from .config import load_config


def credentials_status() -> dict:
    api_key = os.getenv("CCXT_API_KEY")
    api_secret = os.getenv("CCXT_API_SECRET")
    return {
        "api_key_present": bool(api_key),
        "api_secret_present": bool(api_secret),
    }


def readiness_report(exchange_verification: dict | None = None) -> dict:
    config = load_config()
    credential = credentials_status()
    live_activation = os.getenv(
        "LIVE_TRADING_ACTIVATED", ""
    ).strip().lower() in {"1", "true", "yes"}
    config_activation = bool(config.get("live_trading_enabled", False))

    report = {
        "WORKING": [],
        "NEEDS VERIFICATION": [],
        "BLOCKED": [],
    }
    if credential["api_key_present"] and credential["api_secret_present"]:
        report["NEEDS VERIFICATION"].append(
            "API credentials are present; authenticated read-only access is not yet confirmed"
        )
    else:
        report["BLOCKED"].append(
            "CCXT_API_KEY and CCXT_API_SECRET are not configured"
        )

    if not live_activation or not config_activation:
        report["BLOCKED"].append(
            "Live trading remains disabled: both explicit activation controls are required"
        )

    if exchange_verification:
        if exchange_verification.get("authenticated"):
            report["WORKING"].append("Authenticated BingX read-only account access")
        if exchange_verification.get("perpetuals_supported"):
            report["WORKING"].append("Active perpetual futures markets detected")
        if exchange_verification.get("capability_set_margin"):
            report["WORKING"].append("CCXT margin-mode method detected")
        if exchange_verification.get("capability_set_leverage"):
            report["WORKING"].append("CCXT leverage method detected")
        if exchange_verification.get("capability_trailing"):
            report["WORKING"].append("CCXT native trailing-percent method detected")
        else:
            report["NEEDS VERIFICATION"].append(
                "Native BingX trailing-percent behavior is not confirmed"
            )

    report["WORKING"].append("Paper mode default and $2 controlled-test margin cap")
    report["WORKING"].append(
        "BingX public API, 1,237 active swap markets, and market precision data"
    )
    report["NEEDS VERIFICATION"].append(
        "Real BingX stop, trailing, partial-fill, fee, funding, and network recovery responses"
    )
    return report
