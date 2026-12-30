"""Runs one command through the local OpenSSH client."""

import asyncio
import codecs
import os
import shlex
import signal
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from .target import Target

CONNECT_TIMEOUT = 10
# Together these are the 256 KiB output budget. The split keeps a noisy stdout from
# crowding out the error message that explains it.
STDOUT_LIMIT = 192 * 1024
STDERR_LIMIT = 64 * 1024
TERM_GRACE = 2.0
# An absolute path, so that the remote PATH cannot supply another program for the password.
SUDO = "/usr/bin/sudo"

# exited:            ssh returned the remote command's exit status
# connection_failed: ssh gave up before authenticating, so nothing ran remotely
# ssh_error:         ssh failed after authenticating, or the remote command exited 255
Reason = Literal[
    "exited", "connection_failed", "ssh_error", "spawn_failed", "timeout", "interrupted"
]


@dataclass(frozen=True)
class RunResult:
    reason: Reason
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    duration: float = 0.0
    diagnostics: str = ""  # what ssh itself reported, kept apart from remote stderr


class Runner(Protocol):
    async def run(
        self, command: str, timeout: float, interrupt: asyncio.Event, *, sudo: bool = False
    ) -> RunResult: ...


def sudo_command(command: str) -> str:
    """Wrap a command so that root's /bin/sh runs it, with sudo's password read from stdin.

    -k makes sudo ignore cached credentials, so it asks every time. If it does not ask even
    so (NOPASSWD), the unread password must not reach the command: hence /dev/null.
    """
    script = shlex.quote(f"exec </dev/null\n{command}")
    return f"{SUDO} -k -S -p '' -- /bin/sh -c {script}"


class SshRunner:
    def __init__(
        self,
        target: Target,
        *,
        ssh: str,
        log_dir: Path,
        identity_file: Path | None = None,
        extra_options: Sequence[str] = (),
        stdout_limit: int = STDOUT_LIMIT,
        stderr_limit: int = STDERR_LIMIT,
    ) -> None:
        self._target = target
        self._ssh = ssh
        self._log_dir = log_dir
        self._identity_file = identity_file
        self._extra_options = tuple(extra_options)
        self._stdout_limit = stdout_limit
        self._stderr_limit = stderr_limit
        self.sudo_password: bytes | None = None  # in memory only; never log it

    def argv(self, command: str, log_file: str, *, stdin: bool = False) -> list[str]:
        options = [
            "BatchMode=yes",
            "StrictHostKeyChecking=yes",
            "UpdateHostKeys=no",
            "ForwardAgent=no",
            "ForwardX11=no",
            "ClearAllForwardings=yes",
            "Tunnel=no",
            "PermitLocalCommand=no",
            "ControlMaster=no",
            "ControlPath=none",
            f"ConnectTimeout={CONNECT_TIMEOUT}",
            "ConnectionAttempts=1",
            "ServerAliveInterval=15",
            "ServerAliveCountMax=3",
            # VERBOSE is the level that reports successful authentication.
            "LogLevel=VERBOSE",
            *self._extra_options,
        ]
        argv = [self._ssh, "-F", "/dev/null", "-T", "-E", log_file]
        if not stdin:
            argv.append("-n")
        for option in options:
            argv += ["-o", option]
        if self._identity_file is not None:
            argv += ["-o", "IdentitiesOnly=yes", "-i", str(self._identity_file)]
        argv += ["-p", str(self._target.port), "-l", self._target.user]
        # The "--" matters: without it ssh keeps looking for options after the host, so a
        # command starting with "-o" could rewrite the connection.
        return [*argv, "--", self._target.ip, command]

    async def run(
        self, command: str, timeout: float, interrupt: asyncio.Event, *, sudo: bool = False
    ) -> RunResult:
        started = time.monotonic()
        password = self.sudo_password if sudo else None
        if sudo:
            if password is None:
                return RunResult("spawn_failed", diagnostics="no sudo password in this session")
            command = sudo_command(command)
        try:
            log_fd, log_file = tempfile.mkstemp(prefix="ssh-", suffix=".log", dir=self._log_dir)
        except OSError as error:
            return RunResult("spawn_failed", diagnostics=str(error))
        os.close(log_fd)
        try:
            try:
                process = await asyncio.create_subprocess_exec(
                    *self.argv(command, log_file, stdin=sudo),
                    stdin=asyncio.subprocess.PIPE if sudo else asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    # Own session: Ctrl+C reaches us rather than ssh, and ssh has no
                    # terminal on which it could prompt.
                    start_new_session=True,
                )
            except (OSError, ValueError) as error:
                return RunResult("spawn_failed", diagnostics=str(error))
            if process.stdin and password is not None:
                process.stdin.write(password + b"\n")
                process.stdin.close()  # flushes first
            return await self._supervise(process, started, timeout, interrupt, log_file)
        finally:
            Path(log_file).unlink(missing_ok=True)

    async def _supervise(
        self,
        process: asyncio.subprocess.Process,
        started: float,
        timeout: float,
        interrupt: asyncio.Event,
        log_file: str,
    ) -> RunResult:
        assert process.stdout and process.stderr
        stdout = _Capture(process.stdout, self._stdout_limit)
        stderr = _Capture(process.stderr, self._stderr_limit)
        exited = asyncio.create_task(process.wait())
        interrupted = asyncio.create_task(interrupt.wait())
        try:
            await asyncio.wait(
                {exited, interrupted}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
            )
            finished = exited.done()
            timed_out = not finished and not interrupted.done()
        finally:
            interrupted.cancel()
            if not exited.done():
                await _terminate(process, exited)
            await asyncio.wait({stdout.task, stderr.task}, timeout=TERM_GRACE)
            stdout.task.cancel()
            stderr.task.cancel()

        log = _read_log(log_file)
        code = process.returncode
        reason: Reason
        if not finished:
            reason, code = ("timeout" if timed_out else "interrupted"), None
        elif code is None or code < 0:
            reason, code = "ssh_error", None
        elif code != 255:
            reason = "exited"
        elif log.strip() and "Authenticated to " not in log:
            reason, code = "connection_failed", None
        else:
            reason = "ssh_error"
        return RunResult(
            reason,
            exit_code=code,
            stdout=stdout.text(),
            stderr=stderr.text(),
            stdout_truncated=stdout.truncated,
            stderr_truncated=stderr.truncated,
            duration=time.monotonic() - started,
            diagnostics=_diagnostics(log),
        )


class _Capture:
    """Reads a stream to its end, keeping only the first `limit` bytes."""

    def __init__(self, stream: asyncio.StreamReader, limit: int) -> None:
        self._data = bytearray()
        self._limit = limit
        self.truncated = False
        self.task = asyncio.create_task(self._drain(stream))

    async def _drain(self, stream: asyncio.StreamReader) -> None:
        while chunk := await stream.read(65536):
            room = self._limit - len(self._data)
            self._data += chunk[:room]
            if len(chunk) > room:
                self.truncated = True

    def text(self) -> str:
        # When cut short, drop a character split by the cut instead of mangling it.
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        return decoder.decode(bytes(self._data), final=not self.truncated)


async def _terminate(process: asyncio.subprocess.Process, exited: asyncio.Task[int]) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            pass
        await asyncio.wait({exited}, timeout=TERM_GRACE)
        if exited.done():
            return
    await exited


def _read_log(path: str) -> str:
    try:
        with open(path, "rb") as file:
            return file.read(65536).decode("utf-8", errors="replace")
    except OSError:
        return ""


def _diagnostics(log: str) -> str:
    routine = ("Authenticated to ", "Transferred: ", "Bytes per second: ")
    lines = [line.strip() for line in log.splitlines()]
    return "\n".join(line for line in lines if line and not line.startswith(routine))[:2000]
