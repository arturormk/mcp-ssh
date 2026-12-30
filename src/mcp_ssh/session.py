"""The session: one target, at most one command at a time, and the rules for running it."""

import asyncio
import contextlib
import secrets
from collections import deque
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field

from .review import HISTORY, PublicReview, Review, Subject
from .runner import Runner, RunResult
from .target import Target

MAX_COMMAND_BYTES = 16 * 1024
MAX_DESCRIPTION = 300  # short enough not to push the command off the screen
APPROVAL_TIMEOUT = 60.0
AGENT_TIMEOUT = 120.0  # for the client to answer a review in consensus mode

State = Literal["idle", "awaiting_agent", "awaiting_approval", "running", "shutting_down"]
ApprovalMode = Literal["confirm", "auto"]
ReviewScope = Literal["sudo", "all"]
ReviewMode = Literal["advisory", "consensus"]
Action = Literal["proceed", "cancel"]
Decision = Literal["approved", "denied", "timeout"]
Status = Literal[
    "completed",
    "review_pending",
    "no_consensus",
    "expired",
    "not_pending",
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
    reviewing: bool = Field(
        default=False,
        description="True while an automatic check looks at a command before the operator does.",
    )
    review_scope: Literal["off", "sudo", "all"] = Field(
        default="off", description="Which commands a second agent checks before they can run."
    )
    review_mode: ReviewMode | None = Field(
        default=None,
        description="With 'consensus', execute returns 'review_pending' for a checked command "
        "and nothing runs until you answer with the resolve_review tool.",
    )
    review_feedback: bool = Field(
        default=False, description="Whether results can include the second agent's observations."
    )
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
    reason_code: Literal["review_failed"] | None = Field(
        default=None,
        description="'review_failed' means that the operator's automatic check did not work, "
        "not that anyone rejected the command.",
    )
    # Left out when unused, so that nothing changes for clients of other modes.
    executed: bool | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="False if a command that needs your agreement was not started.",
    )
    expires_in_seconds: int | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="With 'review_pending': how long resolve_review will be accepted.",
    )
    review: PublicReview | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="A second agent's opinion of the command, formed before it ran. If absent, "
        "that means neither approval nor objection.",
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


@dataclass
class _Proposal:
    """The extra state of a request that needs the client's agreement after its review."""

    client: str | None
    offered: asyncio.Future[ExecuteResult]  # the answer to the first call
    decision: asyncio.Future[Action]  # made by the second
    vetoed: bool = False


class CommandReviewer(Protocol):
    async def review(self, subject: Subject, interrupt: asyncio.Event) -> Review: ...


class Operator(Protocol):
    """The human at the terminal. Coroutines may be cancelled to withdraw the question."""

    def requested(self, request: Request) -> None: ...
    def reviewing(self, request: Request) -> None: ...
    def reviewed(self, request: Request, review: Review) -> None: ...
    async def veto(self, request: Request, seconds: float | None) -> None:
        """Return only if the operator cancels the request. This is never an approval.

        seconds is None during the review, then the time the client has to answer.
        """

    def agreed(self, request: Request) -> None: ...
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
        reviewer: CommandReviewer | None = None,
        review_scope: ReviewScope = "all",
        deny_on_review_failure: bool = False,
        review_mode: ReviewMode = "advisory",
        review_feedback: bool = False,
        agent_timeout: float = AGENT_TIMEOUT,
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
        self._reviewer = reviewer
        self._review_scope = review_scope
        self._review_mode: ReviewMode = review_mode
        # Consensus needs an actual PASS, so there a failed review can only refuse.
        self._deny_on_review_failure = deny_on_review_failure or review_mode == "consensus"
        self.consensus = reviewer is not None and review_mode == "consensus"
        self.feedback = reviewer is not None and (review_feedback or self.consensus)
        self._agent_timeout = agent_timeout
        self._proposal: _Proposal | None = None
        self._settled: tuple[str, str | None, Status] | None = None  # request, client, outcome
        self._reviewing = False
        self._history: deque[Mapping[str, Any]] = deque(maxlen=HISTORY)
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
            reviewing=self._reviewing,
            review_scope=self._review_scope if self._reviewer else "off",
            review_mode=None if not self._reviewer else self._review_mode,
            review_feedback=self.feedback,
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
        client: str | None = None,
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

        waits = self._needs_approval(request) or self._needs_review(request)
        self._state = "awaiting_approval" if waits else "running"
        proposal = None
        if self.consensus and self._needs_review(request):
            loop = asyncio.get_running_loop()
            proposal = _Proposal(client, loop.create_future(), loop.create_future())
        self._proposal = proposal
        task = asyncio.create_task(self._perform(request, proposal))
        self._active = (request, task)
        try:
            if proposal:
                await asyncio.wait({task, proposal.offered}, return_when=asyncio.FIRST_COMPLETED)
                if not task.done():
                    return proposal.offered.result()  # the task goes on and keeps the slot
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # The client gave up. The task keeps the slot until ssh has been reaped.
            request.interrupt.set()
            raise

    async def resolve(
        self, session_id: str, request_id: str, action: Action, client: str | None = None
    ) -> ExecuteResult:
        """The client's answer to 'review_pending'. Like execute(), claims without an await."""
        if refusal := self._resolve_refusal(session_id, request_id, client):
            self._operator.refused(refusal)
            return refusal
        assert self._active and self._proposal
        request, task = self._active
        self._proposal.decision.set_result(action)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            request.interrupt.set()
            raise

    def _resolve_refusal(
        self, session_id: str, request_id: str, client: str | None
    ) -> ExecuteResult | None:
        # An unknown ID is not echoed: it is the client's text, and would reach the terminal.
        unknown = Request("unknown", "", 0)
        if self._closing:
            return self._result(unknown, "shutting_down", "The operator is ending this session.")
        if session_id != self.id:
            return self._result(
                unknown, "wrong_session", "This session_id is not the current session. Nothing ran."
            )
        if self._active and self._proposal:
            request, _ = self._active
            if (request.id, self._proposal.client) == (request_id, client):
                if self._proposal.decision.done():
                    return self._result(
                        request, "not_pending", "This proposal has already been answered."
                    )
                if self._state == "awaiting_agent" and not request.interrupt.is_set():
                    return None
        if self._settled and self._settled[:2] == (request_id, client):
            return self._result(
                Request(request_id, "", 0),
                "not_pending",
                f"This proposal is closed. It ended with status '{self._settled[2]}'. "
                "Do not send the command again automatically.",
            )
        return self._result(
            unknown, "not_pending", "No proposal with this request_id is waiting for you."
        )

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

    def _needs_review(self, request: Request) -> bool:
        return self._reviewer is not None and (self._review_scope == "all" or request.sudo)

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
            if self._state == "awaiting_agent":
                return "busy", "A reviewed command is waiting for resolve_review, or will expire."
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

    async def _perform(self, request: Request, proposal: _Proposal | None) -> ExecuteResult:
        result = self._result(request, "spawn_failed", "Internal error in mcp-ssh.")
        dispatched = False
        review = None
        try:
            self._operator.requested(request)
            if self._needs_review(request):
                async with self._veto(request, proposal):
                    review = await self._review(request)
            refusal = None
            if proposal and review and not request.interrupt.is_set():
                refusal = await self._concur(request, proposal, review)
            if not refusal and not request.interrupt.is_set():
                refusal = await self._clear(request, review)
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
            self._proposal = None
            self._state = "idle"
        if proposal:
            self._settled = (request.id, proposal.client, result.status)
            if not dispatched:
                result.executed = False
        # After any other outcome the client is not told: it could learn what gets rejected.
        if review and result.status in ("completed", "no_consensus"):
            result.review = review.public
        self._history.append(
            {
                "request_id": request.id,
                "sudo": request.sudo,
                "effects": review.verdict.effects if review and review.verdict else None,
                "outcome": result.status,
                "exit_code": result.exit_code,
            }
        )
        self._operator.finished(request, result)
        if result.remote_state_uncertain and not self._closing:
            self._acknowledgement = asyncio.create_task(self._await_acknowledgement(request))
        return result

    async def _review(self, request: Request) -> Review:
        assert self._reviewer
        subject = Subject(
            request_id=request.id,
            session_id=self.id,
            user=self.target.user,
            host=self.target.ip,
            port=self.target.port,
            command=request.command,
            sudo=request.sudo,
            description=request.description,
            timeout=request.timeout,
            history=tuple(self._history),
        )
        self._operator.reviewing(request)
        self._reviewing = True
        try:
            review = await self._reviewer.review(subject, request.interrupt)
        finally:
            self._reviewing = False
        if not request.interrupt.is_set():
            self._operator.reviewed(request, review)
        return review

    @contextlib.asynccontextmanager
    async def _veto(
        self, request: Request, proposal: _Proposal | None, seconds: float | None = None
    ) -> AsyncIterator[None]:
        """In consensus mode, let the operator cancel the request during the block."""
        if proposal is None:
            yield
            return

        async def watch() -> None:
            await self._operator.veto(request, seconds)
            proposal.vetoed = True
            request.interrupt.set()

        watching = asyncio.create_task(watch())
        try:
            yield
        finally:
            watching.cancel()
            await asyncio.gather(watching, return_exceptions=True)

    async def _concur(
        self, request: Request, proposal: _Proposal, review: Review
    ) -> ExecuteResult | None:
        """Return None if both agents agree or the request was interrupted."""
        if review.outcome is None:
            return None  # _clear() refuses it
        if review.outcome != "PASS":
            return self._result(
                request,
                "no_consensus",
                "The second agent did not clearly agree to this command. Nothing ran, and the "
                "operator was not asked. Do not reword it to get past the review. Submit a "
                "materially different command, or ask the user.",
            )
        self._state = "awaiting_agent"
        pending = self._result(
            request,
            "review_pending",
            "Nothing has run yet. The second agent agreed. Read its observations, then call "
            "resolve_review with this request_id and action 'proceed' or 'cancel'. To change the "
            "command, cancel first, then call execute again. If you have no resolve_review tool, "
            "ask the user to reload the MCP server; the proposal expires by itself.",
        )
        pending.executed = False
        pending.expires_in_seconds = int(self._agent_timeout)
        pending.review = review.public
        interrupted = asyncio.create_task(request.interrupt.wait())
        try:
            async with self._veto(request, proposal, self._agent_timeout):
                proposal.offered.set_result(pending)
                await asyncio.wait(
                    {proposal.decision, interrupted},
                    timeout=self._agent_timeout,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                # No await between here and the checks below, so no answer can slip in.
                decision = proposal.decision.result() if proposal.decision.done() else None
                self._state = "awaiting_approval"
        finally:
            interrupted.cancel()
        if request.interrupt.is_set():
            return None
        if decision is None:
            return self._result(request, "expired", "The agent did not answer. Nothing ran.")
        if decision == "cancel":
            return self._result(request, "cancelled", "The agent cancelled this. Nothing ran.")
        self._operator.agreed(request)
        return None

    async def _clear(self, request: Request, review: Review | None) -> ExecuteResult | None:
        """Return None if the command may run, otherwise the result to send back."""
        if review and review.outcome is None and self._deny_on_review_failure:
            return self._result(
                request,
                "denied",
                "The operator's automatic check of this command did not work. Nothing ran.",
                reason_code="review_failed",
            )
        # A review can only add the question. "PASS" is the one outcome that does not.
        if self._needs_approval(request) or (review and review.outcome != "PASS"):
            return await self._ask(request)
        return None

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
        if self._proposal and self._proposal.vetoed and not self._closing:
            cause = "The operator cancelled this"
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
        reason_code: Literal["review_failed"] | None = None,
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
            reason_code=reason_code,
        )


_UNCERTAIN = (
    "It may have run partially or may still be running. Do not repeat it; "
    "check the remote state first."
)
