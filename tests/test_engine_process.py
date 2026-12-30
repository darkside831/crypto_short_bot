import os

from crypto_short_bot.engine_process import _pid_is_running, engine_status


def test_pid_check_detects_current_process():
    assert _pid_is_running(os.getpid())


def test_pid_check_rejects_nonexistent_process():
    assert not _pid_is_running(2**30)


def test_engine_status_reports_running_and_paused_only_for_live_processes():
    assert engine_status(123, "running", "running") == "RUNNING"
    assert engine_status(123, "paused", "paused") == "PAUSED"
    assert engine_status(
        123,
        "running",
        "running",
        heartbeat_age_seconds=300,
        heartbeat_timeout_seconds=180,
    ) == "STALE HEARTBEAT"
    assert engine_status(123, "stopped", "running") == "PROTECTING"


def test_engine_status_reports_crashed_process_as_error():
    assert engine_status(None, "running", "running") == "ERROR"
    assert engine_status(None, "paused", "paused") == "ERROR"


def test_engine_status_distinguishes_stopped_and_startup_errors():
    assert engine_status(None, "stopped", "stopped") == "STOPPED"
    assert engine_status(None, "error", "error") == "ERROR"
