from crypto_short_bot.readiness import readiness_report


def test_live_is_blocked_without_activation():
    report = readiness_report()
    assert "BLOCKED" in report
    assert any("Live trading remains disabled" in item for item in report["BLOCKED"])
