import asyncio

import pytest

from mcp_ssh.runner import RunResult
from mcp_ssh.session import MAX_COMMAND_BYTES, MAX_DESCRIPTION, Session
from mcp_ssh.target import Target


class FakeRunner:
    def __init__(self, result=None):
        self.result = result or RunResult("exited", exit_code=0, stdout="ok\n")
        self.commands = []
        self.sudo = []
        self.gate = asyncio.Event()
        self.gate.set()
        self.active = 0

    async def run(self, command, timeout, interrupt, *, sudo=False):
        assert self.active == 0
        self.active += 1
        self.commands.append(command)
        self.sudo.append(sudo)
        waits = [asyncio.create_task(e.wait()) for e in (self.gate, interrupt)]
        await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        for wait in waits:
            wait.cancel()
        self.active -= 1
        return RunResult("interrupted") if interrupt.is_set() else self.result


class FakeOperator:
    def __init__(self, decision="approved"):
        self.decision = decision
        self.events = []
        self.answer = asyncio.Event()
        self.answer.set()
        self.acked = asyncio.Event()
        self.withdrawn = False

    def requested(self, request):
        self.events.append(("requested", request.command))

    async def approve(self, request, timeout):
        try:
            await self.answer.wait()
        except asyncio.CancelledError:
            self.withdrawn = True
            raise
        return self.decision

    def started(self, request):
        self.events.append(("started", request.command))

    def finished(self, request, result):
        self.events.append(("finished", result.status))

    def refused(self, result):
        self.events.append(("refused", result.status))

    async def acknowledge(self, request):
        await self.acked.wait()


def scenario(test):
    """Run an async test with a fresh event loop."""

    def wrapper():
        asyncio.run(asyncio.wait_for(test(), 10))

    wrapper.__name__ = test.__name__
    return wrapper


def make(runner=None, operator=None, **kwargs):
    runner, operator = runner or FakeRunner(), operator or FakeOperator()
    session = Session(Target("alice", "192.0.2.1"), runner, operator, **kwargs)
    return session, runner, operator


async def settle():
    for _ in range(10):
        await asyncio.sleep(0)


@scenario
async def test_approved_command_is_run_verbatim():
    session, runner, operator = make()
    command = "  a | b\n\tc  "
    result = await session.execute(session.id, command)
    assert (result.status, result.exit_code, result.stdout) == ("completed", 0, "ok\n")
    assert runner.commands == [command]
    assert operator.events == [
        ("requested", command), ("started", command), ("finished", "completed"),
    ]  # fmt: skip
    assert session.state == "idle"


@scenario
async def test_denied_and_unanswered_run_nothing():
    for decision, status in (("denied", "denied"), ("timeout", "approval_timeout")):
        session, runner, _ = make(operator=FakeOperator(decision))
        result = await session.execute(session.id, "id")
        assert result.status == status and not result.remote_state_uncertain
        assert not runner.commands and session.state == "idle"


@scenario
async def test_auto_mode_does_not_ask_but_does_log():
    session, runner, operator = make(operator=FakeOperator("denied"), mode="auto")
    assert (await session.execute(session.id, "id")).status == "completed"
    assert operator.events[0] == ("requested", "id")


@scenario
async def test_sudo_is_confirmed_even_in_auto_mode():
    for command, sudo in (("id", True), ("sudo -n id", False), ("a; /usr/bin/sudo id", False)):
        for decision, status in (
            ("denied", "denied"), ("timeout", "approval_timeout"), ("approved", "completed"),
        ):  # fmt: skip
            session, runner, operator = make(
                operator=FakeOperator(decision), mode="auto", sudo_available=True
            )
            operator.answer.clear()
            call = asyncio.create_task(session.execute(session.id, command, sudo=sudo))
            await settle()
            assert session.state == "awaiting_approval" and not runner.commands
            operator.answer.set()
            assert (await call).status == status
            assert runner.sudo == ([sudo] if decision == "approved" else [])


@scenario
async def test_failed_plain_sudo_explains_the_sudo_option():
    failed = RunResult("exited", exit_code=1)
    for available, advice in ((True, "sudo=true and leave"), (False, "with --sudo")):
        session, *_ = make(FakeRunner(failed), sudo_available=available)
        assert advice in (await session.execute(session.id, "sudo id")).message
        assert (await session.execute(session.id, "false")).message == ""
    session, *_ = make()
    assert (await session.execute(session.id, "sudo id")).message == ""


@scenario
async def test_sudo_is_refused_unless_enabled():
    session, runner, _ = make()
    assert not session.info().sudo_available
    result = await session.execute(session.id, "id", sudo=True)
    assert result.status == "invalid_arguments" and "--sudo" in result.message
    assert not runner.commands


@scenario
async def test_overlapping_calls_are_refused():
    session, runner, operator = make()
    operator.answer.clear()
    runner.gate.clear()
    first = asyncio.create_task(session.execute(session.id, "first"))
    await settle()
    assert session.info().state == "awaiting_approval"
    assert (await session.execute(session.id, "second")).status == "busy"
    operator.answer.set()
    await settle()
    assert session.info().state == "running"
    assert (await session.execute(session.id, "third")).status == "busy"
    runner.gate.set()
    assert (await first).status == "completed"
    assert runner.commands == ["first"]


@scenario
async def test_simultaneous_calls_have_one_winner():
    session, runner, _ = make(mode="auto")
    results = await asyncio.gather(*(session.execute(session.id, str(i)) for i in range(5)))
    assert sorted(r.status for r in results) == ["busy"] * 4 + ["completed"]
    assert len(runner.commands) == 1


@scenario
async def test_invalid_requests():
    session, runner, operator = make()
    for command, timeout in [
        ("", None), (" \n", None), ("a\0b", None), ("\ud800", None),
        ("x" * (MAX_COMMAND_BYTES + 1), None), ("id", 0), ("id", -5), ("id", 601),
    ]:  # fmt: skip
        assert (await session.execute(session.id, command, timeout)).status == "invalid_arguments"
    result = await session.execute(session.id, "id", description="x" * (MAX_DESCRIPTION + 1))
    assert result.status == "invalid_arguments"
    other, *_ = make()
    assert other.id != session.id
    assert (await session.execute(other.id, "id")).status == "wrong_session"
    assert not runner.commands
    assert {event for event, _ in operator.events} == {"refused"}


@scenario
async def test_uncertain_outcome_blocks_until_acknowledged():
    for reason in ("timeout", "ssh_error"):
        session, runner, operator = make(FakeRunner(RunResult(reason)))
        result = await session.execute(session.id, "id")
        assert result.status == reason and result.remote_state_uncertain
        assert session.info().blocked
        assert (await session.execute(session.id, "id")).status == "blocked"
        assert len(runner.commands) == 1
        operator.acked.set()
        await settle()
        assert not session.info().blocked
        await session.execute(session.id, "id")
        assert len(runner.commands) == 2
        await session.shutdown()


@scenario
async def test_failures_before_dispatch_do_not_block():
    for reason in ("connection_failed", "spawn_failed"):
        session, *_ = make(FakeRunner(RunResult(reason, diagnostics="why")))
        result = await session.execute(session.id, "id")
        assert result.status == reason and "why" in result.message
        assert not result.remote_state_uncertain and not session.blocked


@scenario
async def test_runner_crash_is_treated_as_uncertain():
    session, runner, _ = make()

    async def crash(*args, **kwargs):
        raise RuntimeError("boom")

    runner.run = crash
    result = await session.execute(session.id, "id")
    assert result.status == "ssh_error" and session.blocked
    await session.shutdown()


@scenario
async def test_client_cancels_pending_approval():
    session, runner, operator = make()
    operator.answer.clear()
    call = asyncio.create_task(session.execute(session.id, "id"))
    await settle()
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    await settle()
    assert operator.withdrawn and not runner.commands
    assert session.state == "idle" and not session.blocked


@scenario
async def test_client_cancels_running_command():
    session, runner, operator = make()
    runner.gate.clear()
    call = asyncio.create_task(session.execute(session.id, "id"))
    await settle()
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    await settle()
    assert operator.events[-1] == ("finished", "cancelled")
    assert session.blocked
    await session.shutdown()


@scenario
async def test_shutdown():
    for running in (False, True):
        session, runner, operator = make()
        (runner.gate if running else operator.answer).clear()
        call = asyncio.create_task(session.execute(session.id, "id"))
        await settle()
        await session.shutdown()
        result = await call
        assert result.status == "shutting_down"
        assert result.remote_state_uncertain == running
        assert runner.commands == (["id"] if running else [])
        assert session.info().state == "shutting_down"
        assert (await session.execute(session.id, "id")).status == "shutting_down"
