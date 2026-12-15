"""Cross-process advisory write locks for read-modify-write memory paths.

The open handle is the lock: Windows uses ``msvcrt.locking`` on byte zero,
POSIX uses ``fcntl.flock``. No stale-lock cleanup exists because a crashed
process releases its handle. A small in-process reentrant layer serializes
threads and permits nested memory operations in one thread.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

if os.name == "nt":
    import msvcrt
else:
    import fcntl

_LOCK_TIMEOUT_SEC = 10.0
_STATES: dict[str, "_LockState"] = {}
_STATES_GUARD = threading.Lock()


class _LockState:
    def __init__(self) -> None:
        self.rlock = threading.RLock()
        self.depth = 0
        self.fd: int | None = None


def _state_for(path: Path) -> _LockState:
    key = os.path.normcase(os.path.abspath(str(path)))
    with _STATES_GUARD:
        state = _STATES.get(key)
        if state is None:
            state = _LockState()
            _STATES[key] = state
        return state


def _try_lock_fd(fd: int) -> None:
    if os.name == "nt":
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_fd(fd: int) -> None:
    try:
        if os.name == "nt":
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


class CrossProcessFileLock:
    """Reentrant advisory lock on one lockfile path."""

    def __init__(self, path: Path | str, timeout: float = _LOCK_TIMEOUT_SEC) -> None:
        self.path = Path(path)
        self.timeout = float(timeout)
        self._state: _LockState | None = None

    def __enter__(self) -> "CrossProcessFileLock":
        state = _state_for(self.path)
        state.rlock.acquire()
        try:
            if state.depth == 0:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                fd = self._acquire_os_lock()
                state.fd = fd
            state.depth += 1
            self._state = state
            return self
        except BaseException:
            state.rlock.release()
            raise

    def _acquire_os_lock(self) -> int:
        deadline = time.monotonic() + self.timeout
        delay = 0.005
        while True:
            try:
                fd = os.open(self.path, os.O_RDWR | os.O_CREAT)
            except PermissionError as exc:
                if os.name != "nt" or getattr(exc, "winerror", None) not in (5, 32, 33):
                    raise
            else:
                try:
                    _try_lock_fd(fd)
                except OSError as exc:
                    os.close(fd)
                    if os.name != "nt" and not isinstance(exc, BlockingIOError):
                        raise
                else:
                    return fd
            if time.monotonic() >= deadline:
                raise TimeoutError(f"memory write lock timeout ({self.path})")
            time.sleep(delay)
            delay = min(delay * 2, 0.2)

    def __exit__(self, *_exc: object) -> None:
        state, self._state = self._state, None
        if state is None:
            return
        state.depth -= 1
        try:
            if state.depth == 0:
                fd, state.fd = state.fd, None
                if fd is not None:
                    try:
                        _unlock_fd(fd)
                    finally:
                        os.close(fd)
        finally:
            state.rlock.release()
