from collections.abc import Iterable


def funding_status_display(
    statuses: Iterable[str | None],
) -> tuple[str, str]:
    normalized = {
        status.strip().upper()
        for status in statuses
        if status and status.strip()
    }
    if not normalized:
        return "warning", "YELLOW: FUNDING STATUS UNKNOWN"
    if any("UNAVAILABLE" in status for status in normalized):
        return "error", "RED: FUNDING UNAVAILABLE"
    if any("INCOMPLETE" in status for status in normalized):
        return "warning", "YELLOW: FUNDING INCOMPLETE"
    if all(
        status.startswith("VERIFIED") or status == "NOT_APPLICABLE"
        for status in normalized
    ):
        if all(status == "NOT_APPLICABLE" for status in normalized):
            return "info", "FUNDING NOT APPLICABLE"
        return "success", "GREEN: FUNDING VERIFIED OR NOT APPLICABLE"
    if any(status.startswith("ESTIMATED") for status in normalized):
        return "warning", "YELLOW: FUNDING ESTIMATED"
    return "warning", "YELLOW: FUNDING STATUS UNKNOWN"
