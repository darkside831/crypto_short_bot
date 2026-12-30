import pytest

from crypto_short_bot.funding_status import funding_status_display


@pytest.mark.parametrize(
    ("statuses", "expected"),
    [
        ([], ("warning", "YELLOW: FUNDING STATUS UNKNOWN")),
        (
            ["ESTIMATED_CONFIRMED_RATE_HISTORY"],
            ("warning", "YELLOW: FUNDING ESTIMATED"),
        ),
        (
            ["VERIFIED_ACCOUNT_HISTORY", "ESTIMATED_RATE_HISTORY"],
            ("warning", "YELLOW: FUNDING ESTIMATED"),
        ),
        (["INCOMPLETE"], ("warning", "YELLOW: FUNDING INCOMPLETE")),
        (["UNAVAILABLE"], ("error", "RED: FUNDING UNAVAILABLE")),
        (
            ["VERIFIED_ACCOUNT_HISTORY"],
            ("success", "GREEN: FUNDING VERIFIED OR NOT APPLICABLE"),
        ),
        (
            ["VERIFIED_ACCOUNT_HISTORY", "NOT_APPLICABLE"],
            ("success", "GREEN: FUNDING VERIFIED OR NOT APPLICABLE"),
        ),
        (["NOT_APPLICABLE"], ("info", "FUNDING NOT APPLICABLE")),
    ],
)
def test_funding_status_is_not_overstated(statuses, expected):
    assert funding_status_display(statuses) == expected
