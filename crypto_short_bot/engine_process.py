import os
import subprocess
import sys
import time
import ctypes
from ctypes import wintypes
from pathlib import Path

from .storage import DATA_DIR

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LOCK_PATH = DATA_DIR / ".paper-engine.lock"
LOG_PATH = DATA_DIR / "paper_engine.log"


def _pid_is_running(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = (
            wintypes.DWORD,
            wintypes.BOOL,
            wintypes.DWORD,
        )
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel32.OpenProcess(0x00100000, False, pid)
        if not handle:
            return ctypes.get_last_error() == 5
        try:
            return kernel32.WaitForSingleObject(handle, 0) == 0x00000102
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def engine_pid() -> int | None:
    try:
        pid = int(LOCK_PATH.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None
    return pid if _pid_is_running(pid) else None


def engine_status(
    process_id: int | None,
    control_status: str,
    runtime_status: str,
    *,
    heartbeat_age_seconds: float | None = None,
    heartbeat_timeout_seconds: float | None = None,
) -> str:
    if process_id and control_status == "running":
        if (
            heartbeat_timeout_seconds is not None
            and (
                heartbeat_age_seconds is None
                or heartbeat_age_seconds > heartbeat_timeout_seconds
            )
        ):
            return "STALE HEARTBEAT"
        return "RUNNING"
    if process_id and control_status == "paused":
        if (
            heartbeat_timeout_seconds is not None
            and (
                heartbeat_age_seconds is None
                or heartbeat_age_seconds > heartbeat_timeout_seconds
            )
        ):
            return "STALE HEARTBEAT"
        return "PAUSED"
    if process_id and control_status == "stopped" and runtime_status == "running":
        return "PROTECTING"
    if control_status == "error" or runtime_status == "error":
        return "ERROR"
    if control_status in {"running", "paused"}:
        return "ERROR"
    return "STOPPED"


def start_paper_engine() -> tuple[bool, str]:
    existing_pid = engine_pid()
    if existing_pid:
        return False, f"Paper engine already running (PID {existing_pid})"

    if LOCK_PATH.exists():
        try:
            age_seconds = time.time() - LOCK_PATH.stat().st_mtime
        except OSError:
            age_seconds = 0
        if age_seconds < 20:
            return False, "Paper engine startup is already in progress"
        try:
            LOCK_PATH.unlink()
        except OSError as exc:
            return False, f"Cannot clear stale engine lock: {exc}"

    try:
        lock_fd = os.open(
            LOCK_PATH,
            os.O_CREAT | os.O_EXCL | os.O_WRONLY,
        )
        os.write(lock_fd, b"starting")
        os.close(lock_fd)
    except FileExistsError:
        return False, "Another process is starting the paper engine"
    except OSError as exc:
        return False, f"Cannot create engine lock: {exc}"

    try:
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        if os.name == "nt":
            flags |= getattr(subprocess, "DETACHED_PROCESS", 0)
        with LOG_PATH.open("a", encoding="utf-8") as log_file:
            process = subprocess.Popen(
                [sys.executable, "-m", "crypto_short_bot.main", "--paper"],
                cwd=PROJECT_ROOT,
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                creationflags=flags,
                close_fds=True,
            )
        LOCK_PATH.write_text(str(process.pid), encoding="ascii")
    except Exception as exc:
        try:
            LOCK_PATH.unlink(missing_ok=True)
        except OSError:
            pass
        return False, f"Paper engine failed to start: {exc}"
    return True, f"Paper engine starting (PID {process.pid})"


def claim_engine_slot() -> bool:
    current_pid = os.getpid()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            content = LOCK_PATH.read_text(encoding="ascii").strip()
        except FileNotFoundError:
            try:
                fd = os.open(LOCK_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(current_pid).encode("ascii"))
                os.close(fd)
                return True
            except FileExistsError:
                continue
        except OSError:
            return False

        if content == "starting":
            time.sleep(0.1)
            continue
        try:
            owner_pid = int(content)
        except ValueError:
            return False
        if owner_pid == current_pid:
            return True
        if _pid_is_running(owner_pid):
            return False
        try:
            LOCK_PATH.unlink()
        except OSError:
            return False
    return False


def release_engine_lock() -> None:
    try:
        content = LOCK_PATH.read_text(encoding="ascii").strip()
        if content in {"starting", str(os.getpid())} or not _pid_is_running(int(content)):
            LOCK_PATH.unlink(missing_ok=True)
    except OSError:
        pass
    except ValueError:
        try:
            LOCK_PATH.unlink(missing_ok=True)
        except OSError:
            pass
