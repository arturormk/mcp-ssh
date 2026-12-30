"""The session: one target, at most one command at a time, and the rules for running it."""

import asyncio
import secrets
from dataclasses import dataclass, field
from typing import Literal, Protocol

from pydantic import BaseModel, Field

from .runner import Runner, RunResult
from .target import Target

MAX_COMMAND_BYTES = 16 * 1024
MAX_DESCRIPTION = 300  # short enough not to push the command off the screen
APPROVAL_TIMEOUT = 60.0

State = Literal["idle", "awaiting_approval", "running", "shutting_down"]
ApprovalMode = Literal["confirm", "auto"]
Decision = Literal["approved", "denied", "timeout"]
Status = Literal[
    "completed",
    "invalid_arguments",
    "wrong_session",
    "busy",
    "blocked",
    "denied",
    "approval_timeout",
    "spawn_failed",
    "connection_failed",
    "ssh_error",
    "timeout",
    "cancelled",
    "shutting_down",
]


class SessionInfo(BaseModel):
    session_id: str
    user: str
    ip: str
    ssh_port: int
    approval_mode: ApprovalMode = Field(
        description="In 'auto' mode, commands that use sudo still need the operator's approval."
    )
    sudo_available: bool = Field(description="Whether execute accepts sudo=true.")
    state: State
    blocked: bool = Field(
        description="True while the operator must acknowledge an uncertain earlier command "
        "before another can run."
    )
    default_timeout_seconds: int
    max_timeout_seconds: int


class ExecuteResult(BaseModel):
    session_id: str
    request_id: str
    status: Status = Field(
        description="'completed' means the remote command ran and exit_code is its status, "
        "which may be nonzero. 'message' explains every other value and may add advice."
    )
    message: str = ""
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    duration_ms: int = 0
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    remote_state_uncertain: bool = Field(
        default=False,
        description="True if the command may have run partially, or may still be running.",
    )


@dataclass(frozen=True)
class Request:
    id: str
    command: str
    timeout: int
    sudo: bool = False
    description: str = ""  # the client's claim; only ever displayed
    interrupt: asyncio.Event = field(default_factory=asyncio.Event, compare=False)

    @property
    def uses_sudo(self) -> bool:
        # Searching the text is a safety net for accounts with passwordless sudo. A command
        # can hide the word; only the sudo field is a reliable signal.
        return self.sudo or "sudo" in self.command


class Operator(Protocol):
    """The human at the terminal. Coroutines may be cancelled to withdraw the question."""

    def requested(self, request: Request) -> None: ...
    async def approve(self, request: Request, timeout: float) -> Decision: ...
    def started(self, request: Request) -> None: ...
    def finished(self, request: Request, result: ExecuteResult) -> None: ...
    def refused(self, result: ExecuteResult) -> None: ...
    async def acknowledge(self, request: Request) -> None: ...


class Session:
    """All methods run on one event loop; check-and-claim in execute() has no await in it."""

    def __init__(
        self,
        target: Target,
        runner: Runner,
        operator: Operator,
        *,
        mode: ApprovalMode = "confirm",
        sudo_available: bool = False,
        default_timeout: int = 60,
        max_timeout: int = 600,
        approval_timeout: float = APPROVAL_TIMEOUT,
    ) -> None:
        self.id = secrets.token_urlsafe(16)
        self.target = target
        self.mode: ApprovalMode = mode
        self.sudo_available = sudo_available
        self.default_timeout = default_timeout
        self.max_timeout = max_timeout
        self._approval_timeout = approval_timeout
        self._runner = runner
        self._operator = operator
        self._state: State = "idle"
        self._closing = False
        self._active: tuple[Request, asyncio.Task[ExecuteResult]] | None = None
        self._acknowledgement: asyncio.Task[None] | None = None

    @property
    def state(self) -> State:
        return "shutting_down" if self._closing else self._state

    @property
    def blocked(self) -> bool:
        return self._acknowledgement is not None

    def info(self) -> SessionInfo:
        return SessionInfo(
            session_id=self.id,
            user=self.target.user,
            ip=self.target.ip,
            ssh_port=self.target.port,
            approval_mode=self.mode,
            sudo_available=self.sudo_available,
            state=self.state,
            blocked=self.blocked,
            default_timeout_seconds=self.default_timeout,
            max_timeout_seconds=self.max_timeout,
        )

    async def execute(
        self,
        session_id: str,
        command: str,
        timeout: int | None = None,
        sudo: bool = False,
        description: str = "",
    ) -> ExecuteResult:
        request = Request(
            secrets.token_hex(4),
            command,
            self.default_timeout if timeout is None else timeout,
            sudo,
            description,
        )
        if refusal := self._refusal(session_id, request):
            status, message = refusal
            result = self._result(request, status, message)
            self._operator.refused(result)
            return result

        self._state = "awaiting_approval" if self._needs_approval(request) else "running"
        task = asyncio.create_task(self._perform(request))
        self._active = (request, task)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # The client gave up. The task keeps the slot until ssh has been reaped.
            request.interrupt.set()
            raise

    async def shutdown(self) -> None:
        """Refuse new work, then stop whatever is pending or running."""
        self._closing = True
        if self._active:
            request, task = self._active
            request.interrupt.set()
            await asyncio.wait({task})
        if self._acknowledgement:
            self._acknowledgement.cancel()

    def _needs_approval(self, request: Request) -> bool:
        return self.mode == "confirm" or request.uses_sudo

    def _refusal(self, session_id: str, request: Request) -> tuple[Status, str] | None:
        if self._closing:
            return "shutting_down", "The operator is ending this session."
        if session_id != self.id:
            return (
                "wrong_session",
                "This session_id is not the current session. Call session_info and check that "
                "the target is still the one you were authorized to use.",
            )
        if problem := self._argument_problem(request):
            return "invalid_arguments", problem
        if self.blocked:
            return (
                "blocked",
                "An earlier command ended with uncertain remote state. The operator must "
                "acknowledge this in the mcp-ssh terminal before anything else can run.",
            )
        if self._active:
            return "busy", "Another command is pending or running. Commands are not queued."
        return None

    def _argument_problem(self, request: Request) -> str | None:
        if not request.command.strip():
            return "command must not be empty."
        if "\0" in request.command:
            return "command must not contain NUL characters."
        try:
            size = len(request.command.encode("utf-8"))
        except UnicodeEncodeError:
            return "command is not valid Unicode text."
        if size > MAX_COMMAND_BYTES:
            return f"command is longer than {MAX_COMMAND_BYTES} bytes."
        if not 1 <= request.timeout <= self.max_timeout:
            return f"timeout_seconds must be between 1 and {self.max_timeout}."
        if len(request.description) > MAX_DESCRIPTION:
            return f"description is longer than {MAX_DESCRIPTION} characters."
        if request.sudo and not self.sudo_available:
            return "sudo is not enabled. The operator would have to restart mcp-ssh with --sudo."
        return None

    async def _perform(self, request: Request) -> ExecuteResult:
        result = self._result(request, "spawn_failed", "Internal error in mcp-ssh.")
        dispatched = False
        try:
            self._operator.requested(request)
            refusal = await self._ask(request) if self._needs_approval(request) else None
            if request.interrupt.is_set():
                result = self._interrupted(request, None)
            elif refusal:
                result = refusal
            else:
                self._state = "running"
                self._operator.started(request)
                dispatched = True
                run = await self._runner.run(
                    request.command, request.timeout, request.interrupt, sudo=request.sudo
                )
                result = self._interpret(request, run)
        except Exception as error:  # report it, and fail towards "uncertain"
            result = self._result(
                request,
                "ssh_error" if dispatched else "spawn_failed",
                f"Internal error in mcp-ssh: {type(error).__name__}",
                remote_state_uncertain=dispatched,
            )
        finally:
            self._active = None
            self._state = "idle"
        self._operator.finished(request, result)
        if result.remote_state_uncertain and not self._closing:
            self._acknowledgement = asyncio.create_task(self._await_acknowledgement(request))
        return result

    async def _ask(self, request: Request) -> ExecuteResult | None:
        """Return None if approved, otherwise the result to send back."""
        question = asyncio.create_task(self._operator.approve(request, self._approval_timeout))
        interrupted = asyncio.create_task(request.interrupt.wait())
        try:
            await asyncio.wait({question, interrupted}, return_when=asyncio.FIRST_COMPLETED)
            decision = question.result() if question.done() else "denied"
        finally:
            question.cancel()
            interrupted.cancel()
            await asyncio.gather(question, interrupted, return_exceptions=True)
        if decision == "approved":
            return None
        if decision == "timeout":
            return self._result(
                request, "approval_timeout", "The operator did not answer in time. Nothing ran."
            )
        return self._result(request, "denied", "The operator rejected this command. Nothing ran.")

    async def _await_acknowledgement(self, request: Request) -> None:
        await self._operator.acknowledge(request)
        self._acknowledgement = None

    def _interrupted(self, request: Request, run: RunResult | None) -> ExecuteResult:
        status: Status = "shutting_down" if self._closing else "cancelled"
        cause = "The session ended" if self._closing else "The request was cancelled"
        if run is None:
            return self._result(request, status, f"{cause} before the command started.")
        return self._result(
            request,
            status,
            f"{cause} while the command was running. {_UNCERTAIN}",
            run,
            remote_state_uncertain=True,
        )

    def _interpret(self, request: Request, run: RunResult) -> ExecuteResult:
        detail = f"\nssh reported: {run.diagnostics}" if run.diagnostics else ""
        match run.reason:
            case "exited":
                return self._result(request, "completed", self._sudo_hint(request, run), run)
            case "interrupted":
                return self._interrupted(request, run)
            case "connection_failed":
                return self._result(
                    request,
                    "connection_failed",
                    "ssh could not connect or authenticate. Nothing ran. The operator should "
                    f"check that ordinary ssh to this target works.{detail}",
                    run,
                )
            case "spawn_failed":
                return self._result(
                    request, "spawn_failed", f"The local ssh client did not start.{detail}", run
                )
            case "timeout":
                message = f"No result within {request.timeout}s; ssh was stopped. {_UNCERTAIN}"
                return self._result(
                    request, "timeout", message + detail, run, remote_state_uncertain=True
                )
            case "ssh_error":
                message = (
                    "Either the connection failed after login or the command itself exited "
                    f"with status 255; ssh does not distinguish these. {_UNCERTAIN}"
                )
                return self._result(
                    request, "ssh_error", message + detail, run, remote_state_uncertain=True
                )

    def _sudo_hint(self, request: Request, run: RunResult) -> str:
        # Judged by the command, since sudo's own error text depends on the remote locale.
        if request.sudo or "sudo" not in request.command or run.exit_code == 0:
            return ""
        if self.sudo_available:
            return (
                "If sudo could not ask for a password: call execute with sudo=true and leave "
                "the word sudo out of the command. If your execute tool has no sudo parameter, "
                "its definition is outdated; ask the user to reload the MCP server."
            )
        return (
            "If sudo could not ask for a password: the operator would have to restart mcp-ssh "
            "with --sudo, after which execute accepts sudo=true."
        )

    def _result(
        self,
        request: Request,
        status: Status,
        message: str,
        run: RunResult | None = None,
        *,
        remote_state_uncertain: bool = False,
    ) -> ExecuteResult:
        run = run or RunResult("exited")
        return ExecuteResult(
            session_id=self.id,
            request_id=request.id,
            status=status,
            message=message,
            exit_code=run.exit_code,
            stdout=run.stdout,
            stderr=run.stderr,
            duration_ms=round(run.duration * 1000),
            stdout_truncated=run.stdout_truncated,
            stderr_truncated=run.stderr_truncated,
            remote_state_uncertain=remote_state_uncertain,
        )


_UNCERTAIN = (
    "It may have run partially or may still be running. Do not repeat it; "
    "check the remote state first."
)
