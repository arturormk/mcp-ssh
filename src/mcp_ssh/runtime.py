"""Private per-user runtime files: the single-session lock and the bearer credential."""

import fcntl
import json
import os
import secrets
import stat
import time
from pathlib import Path

CREDENTIAL = "credential.json"
LOCK = "lock"


class RuntimeStateError(Exception):
    pass


def _runtime_dir() -> Path:
    # MCP clients may start the header helper with a reduced environment, so fall back to
    # the standard location. Either way it has to pass the checks below.
    base = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    if not base.is_absolute():
        raise RuntimeStateError("XDG_RUNTIME_DIR must be an absolute path")
    _check_private_dir(base)
    return base / "mcp-ssh"


def _check_private_dir(path: Path) -> None:
    try:
        info = path.lstat()
    except OSError as error:
        raise RuntimeStateError(f"no usable runtime directory: {path}: {error.strerror}") from None
    if not stat.S_ISDIR(info.st_mode):
        raise RuntimeStateError(f"{path} is not a directory (symlinks are refused)")
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise RuntimeStateError(f"{path} must be owned by you with mode 0700")


def _open_private(path: Path, flags: int) -> int:
    try:
        fd = os.open(path, flags | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except FileNotFoundError:
        raise
    except OSError as error:
        raise RuntimeStateError(f"cannot open {path}: {error.strerror}") from None
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) & 0o077
    ):
        os.close(fd)
        raise RuntimeStateError(f"{path} must be a regular file owned by you with mode 0600")
    return fd


class SessionFiles:
    """Held for the life of a foreground session.

    The kernel drops the lock when the process ends for any reason, so a crash needs no
    manual recovery: leftover files are replaced on the next start.
    """

    def __init__(self) -> None:
        self.dir = _runtime_dir()
        self.dir.mkdir(mode=0o700, exist_ok=True)
        _check_private_dir(self.dir)
        self._lock_fd = _open_private(self.dir / LOCK, os.O_RDWR | os.O_CREAT)
        # Retry briefly: auth-headers takes this lock for an instant to test for a session.
        for attempt in range(5):
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if attempt == 4:
                    os.close(self._lock_fd)
                    raise RuntimeStateError("another mcp-ssh session is already running") from None
                time.sleep(0.05)
        self.revoke()
        for leftover in self.dir.glob("ssh-*.log"):
            leftover.unlink(missing_ok=True)

    def publish(self, token: str) -> None:
        temporary = self.dir / f"{CREDENTIAL}.{secrets.token_hex(8)}"
        fd = _open_private(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        with os.fdopen(fd, "w") as file:
            json.dump({"token": token}, file)
        os.replace(temporary, self.dir / CREDENTIAL)

    def revoke(self) -> None:
        for path in self.dir.glob(f"{CREDENTIAL}*"):
            path.unlink(missing_ok=True)

    def close(self) -> None:
        self.revoke()
        # The lock file stays: unlinking it would let two processes lock different inodes.
        os.close(self._lock_fd)


def read_token() -> str:
    """Return the live session's credential, for `mcp-ssh auth-headers`."""
    offline = RuntimeStateError("no mcp-ssh session is running")
    directory = _runtime_dir()
    if not directory.exists():
        raise offline
    _check_private_dir(directory)
    try:
        lock_fd = _open_private(directory / LOCK, os.O_RDONLY)
    except FileNotFoundError:
        raise offline from None
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        pass  # held by a live session, as it should be
    else:
        raise offline
    finally:
        os.close(lock_fd)
    try:
        with os.fdopen(_open_private(directory / CREDENTIAL, os.O_RDONLY)) as file:
            return str(json.load(file)["token"])
    except (FileNotFoundError, ValueError, KeyError, TypeError):
        raise offline from None
