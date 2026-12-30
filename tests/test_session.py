import asyncio

import pytest

from mcp_ssh.review import PublicReview, Review, Verdict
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
        self.vetoed = asyncio.Event()

    def requested(self, request):
        self.events.append(("requested", request.command))

    def reviewing(self, request):
        self.events.append(("reviewing", request.command))

    def reviewed(self, request, review):
        self.events.append(("reviewed", review.outcome))

    async def veto(self, request, seconds):
        self.events.append(("may cancel", seconds))
        await self.vetoed.wait()

    def agreed(self, request):
        self.events.append(("agreed", request.command))

    async def approve(self, request, timeout):
        self.events.append(("asked", request.command))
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


class FakeReviewer:
    def __init__(self, outcome="PASS", feedback=False):
        self.outcome = outcome
        self.feedback = feedback
        self.subjects = []
        self.gate = asyncio.Event()
        self.gate.set()

    async def review(self, subject, interrupt):
        self.subjects.append(subject)
        waits = [asyncio.create_task(e.wait()) for e in (self.gate, interrupt)]
        await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        for wait in waits:
            wait.cancel()
        if self.outcome is None:
            return Review(None, subject.digest(), 0, failure="broken")
        verdict = Verdict(
            version=1, request_id=subject.request_id, decision=self.outcome, risk="low",
            mission_fit="aligned", privilege="ordinary", effects=["file_read"],
            description_match="consistent", summary="PRIVATE-NOTE", uncertainties=[],
        )  # fmt: skip
        public = PublicReview(
            agent="fake", decision=self.outcome, risk="low", observations=[f"On {subject.command}."]
        )
        return Review(
            self.outcome, subject.digest(), 0, verdict, public=public if self.feedback else None
        )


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
        ("requested", command), ("asked", command), ("started", command), ("finished", "completed"),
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


@scenario
async def test_review_only_ever_adds_the_question():
    for outcome in ("PASS", "ASK", "WARN", None):
        for mode in ("auto", "confirm"):
            for command, sudo in (("id", False), ("id", True), ("sudo id", False)):
                for decision in ("approved", "denied", "timeout"):
                    session, runner, operator = make(
                        operator=FakeOperator(decision), mode=mode, sudo_available=True,
                        reviewer=FakeReviewer(outcome),
                    )  # fmt: skip
                    result = await session.execute(session.id, command, sudo=sudo)
                    asked = ("asked", command) in operator.events
                    needed = mode == "confirm" or sudo or "sudo" in command
                    assert asked == (needed or outcome != "PASS")
                    ran = not asked or decision == "approved"
                    assert runner.commands == ([command] if ran else [])
                    assert runner.sudo == ([sudo] if ran else [])
                    assert (result.status == "completed") == ran
                    assert "PRIVATE-NOTE" not in result.model_dump_json()
                    assert result.reason_code is None and not session.blocked


@scenario
async def test_review_scope_sudo_leaves_other_commands_alone():
    reviewer = FakeReviewer("WARN")
    session, runner, operator = make(
        mode="auto", sudo_available=True, reviewer=reviewer, review_scope="sudo"
    )
    await session.execute(session.id, "id")
    assert reviewer.subjects == [] and ("asked", "id") not in operator.events
    await session.execute(session.id, "id", sudo=True)
    assert len(reviewer.subjects) == 1 and ("asked", "id") in operator.events


@scenario
async def test_failed_review_can_be_set_to_refuse():
    for outcome, status, code in ((None, "denied", "review_failed"), ("WARN", "completed", None)):
        session, runner, operator = make(
            reviewer=FakeReviewer(outcome), deny_on_review_failure=True
        )
        result = await session.execute(session.id, "id")
        assert (result.status, result.reason_code) == (status, code)
        assert bool(runner.commands) == (status == "completed")
        assert not result.remote_state_uncertain


@scenario
async def test_no_review_for_refused_requests():
    reviewer = FakeReviewer()
    session, runner, _ = make(FakeRunner(RunResult("timeout")), mode="auto", reviewer=reviewer)
    assert (await session.execute("other", "id")).status == "wrong_session"
    assert (await session.execute(session.id, "")).status == "invalid_arguments"
    assert (await session.execute(session.id, "id", sudo=True)).status == "invalid_arguments"
    assert reviewer.subjects == []
    reviewer.gate.clear()
    first = asyncio.create_task(session.execute(session.id, "id"))
    await settle()
    info = session.info()
    assert info.state == "awaiting_approval" and info.reviewing
    assert (await session.execute(session.id, "id")).status == "busy"
    reviewer.gate.set()
    assert (await first).status == "timeout" and not session.info().reviewing
    assert (await session.execute(session.id, "id")).status == "blocked"
    assert len(reviewer.subjects) == 1
    await session.shutdown()


@scenario
async def test_stopping_during_review_runs_nothing():
    for shutdown in (False, True):
        for mode in ("auto", "confirm"):
            reviewer = FakeReviewer()
            reviewer.gate.clear()
            session, runner, operator = make(mode=mode, reviewer=reviewer)
            call = asyncio.create_task(session.execute(session.id, "id"))
            await settle()
            if shutdown:
                await session.shutdown()
                assert (await call).status == "shutting_down"
            else:
                call.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await call
                await settle()
                assert operator.events[-1] == ("finished", "cancelled")
                assert session.state == "idle"
            assert not runner.commands and not session.blocked
            assert not {"asked", "reviewed", "started"} & {event for event, _ in operator.events}


@scenario
async def test_a_crashing_reviewer_runs_nothing():
    session, runner, _ = make(mode="auto", reviewer=FakeReviewer())

    async def crash(*args):
        raise RuntimeError("boom")

    session._reviewer.review = crash
    assert (await session.execute(session.id, "id")).status == "spawn_failed"
    assert not runner.commands and session.state == "idle" and not session.info().reviewing


@scenario
async def test_reviewer_sees_the_exact_request_and_a_short_history():
    reviewer = FakeReviewer()
    session, runner, _ = make(mode="auto", reviewer=reviewer)
    command = "cat <<'E'\n  $x\t\nE\n"
    for _ in range(10):
        await session.execute(session.id, command, 7, description="why")
    subject = reviewer.subjects[-1]
    assert (subject.command, subject.timeout, subject.description) == (command, 7, "why")
    assert (subject.user, subject.host, subject.session_id) == ("alice", "192.0.2.1", session.id)
    assert reviewer.subjects[0].history == () and len(subject.history) == 8
    assert subject.history[-1] == {
        "request_id": reviewer.subjects[-2].request_id, "sudo": False,
        "effects": ["file_read"], "outcome": "completed", "exit_code": 0,
    }  # fmt: skip


def consensus(outcome="PASS", operator=None, **kwargs):
    reviewer = FakeReviewer(outcome, feedback=True)
    return make(operator=operator, reviewer=reviewer, review_mode="consensus", **kwargs)


def names(operator):
    return [event for event, _ in operator.events]


@scenario
async def test_consensus_needs_every_decision_in_order():
    for mode in ("confirm", "auto"):
        for sudo in (False, True):
            for decision in ("approved", "denied", "timeout"):
                session, runner, operator = consensus(
                    operator=FakeOperator(decision), mode=mode, sudo_available=True
                )
                offer = await session.execute(session.id, "id", sudo=sudo)
                assert (offer.status, offer.executed) == ("review_pending", False)
                assert offer.expires_in_seconds == 120
                assert offer.review.observations == ["On id."]
                assert "PRIVATE-NOTE" not in offer.model_dump_json()
                await settle()
                assert session.info().state == "awaiting_agent"
                assert not runner.commands and "asked" not in names(operator)
                assert (await session.execute(session.id, "ls")).status == "busy"

                result = await session.resolve(session.id, offer.request_id, "proceed")
                asked = mode == "confirm" or sudo
                ran = not asked or decision == "approved"
                order = ["requested", "reviewing", "may cancel", "reviewed", "may cancel", "agreed"]
                order += ["asked"] * asked + ["started"] * ran + ["finished"]
                assert sorted(names(operator)[1:3]) == sorted(order[1:3])
                seen = [name for name in names(operator) if name != "refused"]
                assert seen[3:] == order[3:]
                assert runner.commands == ["id"] * ran and runner.sudo == [sudo] * ran
                assert (result.status == "completed") == ran
                assert (result.review is not None) == ran
                assert result.executed is (None if ran else False)
                assert session.state == "idle" and len(session._reviewer.subjects) == 1


@scenario
async def test_no_consensus_asks_nobody():
    for outcome in ("ASK", "WARN", None):
        session, runner, operator = consensus(outcome, mode="confirm")
        result = await session.execute(session.id, "id")
        assert result.executed is False and "PRIVATE-NOTE" not in result.model_dump_json()
        if outcome:
            assert (result.status, result.review.decision) == ("no_consensus", outcome)
        else:
            assert (result.status, result.reason_code) == ("denied", "review_failed")
            assert result.review is None
        late = await session.resolve(session.id, result.request_id, "proceed")
        assert late.status == "not_pending"
        assert not runner.commands and not {"asked", "agreed"} & set(names(operator))
        assert session.state == "idle"
        # The same command in advisory mode gives the operator one decision.
        advisory, runner, operator = make(mode="auto", reviewer=FakeReviewer(outcome))
        assert (await advisory.execute(advisory.id, "id")).status == "completed"
        assert names(operator).count("asked") == 1


@scenario
async def test_cancel_then_revise():
    session, runner, operator = consensus()
    first = await session.execute(session.id, "id")
    result = await session.resolve(session.id, first.request_id, "cancel")
    assert (result.status, result.executed, result.review) == ("cancelled", False, None)
    assert not runner.commands and "asked" not in names(operator)
    second = await session.execute(session.id, "ls")
    assert second.status == "review_pending" and second.request_id != first.request_id
    assert second.review.observations == ["On ls."]
    stale = await session.resolve(session.id, first.request_id, "proceed")
    assert stale.status == "not_pending" and "cancelled" in stale.message
    assert session.state == "awaiting_agent"
    assert (await session.resolve(session.id, second.request_id, "proceed")).stdout == "ok\n"
    assert runner.commands == ["ls"] and len(session._reviewer.subjects) == 2


@scenario
async def test_only_the_same_client_can_resolve():
    session, runner, operator = consensus(mode="auto")
    offer = await session.execute(session.id, "id", client="a")
    evil = "\x1b[2J"
    for session_id, request_id, client, status in (
        (session.id, offer.request_id, "b", "not_pending"),
        (session.id, offer.request_id, None, "not_pending"),
        (session.id, evil, "a", "not_pending"),
        ("other", offer.request_id, "a", "wrong_session"),
    ):
        result = await session.resolve(session_id, request_id, "proceed", client)
        assert result.status == status and evil not in result.model_dump_json()
        assert offer.request_id not in result.model_dump_json()
    assert not runner.commands
    done = await session.resolve(session.id, offer.request_id, "proceed", "a")
    assert done.status == "completed"
    other = await session.resolve(session.id, offer.request_id, "proceed", "b")
    assert "completed" not in other.message


@scenario
async def test_racing_answers_dispatch_at_most_once():
    for actions in (("proceed", "proceed"), ("proceed", "cancel"), ("cancel", "proceed")):
        session, runner, _ = consensus(mode="auto")
        offer = await session.execute(session.id, "id")
        first, second = await asyncio.gather(
            *(session.resolve(session.id, offer.request_id, action) for action in actions)
        )
        proceeded = actions[0] == "proceed"
        assert first.status == ("completed" if proceeded else "cancelled")
        assert second.status == "not_pending"
        assert runner.commands == ["id"] * proceeded


@scenario
async def test_proposals_expire():
    session, runner, operator = consensus(mode="auto", agent_timeout=0.05)
    offer = await session.execute(session.id, "id")
    await asyncio.sleep(0.15)
    assert operator.events[-1] == ("finished", "expired") and session.state == "idle"
    late = await session.resolve(session.id, offer.request_id, "proceed")
    assert late.status == "not_pending" and "expired" in late.message
    assert not runner.commands and "asked" not in names(operator)


@scenario
async def test_answers_around_the_moment_of_expiry():
    for delay in (0.018, 0.019, 0.02, 0.021, 0.022):
        session, runner, operator = consensus(mode="auto", agent_timeout=0.02)
        offer = await session.execute(session.id, "id")
        await asyncio.sleep(delay)
        result = await session.resolve(session.id, offer.request_id, "proceed")
        await settle()
        assert result.status in ("completed", "not_pending")
        assert runner.commands == ["id"] * (result.status == "completed")
        assert session.state == "idle"


@scenario
async def test_operator_cancels_in_consensus_mode():
    # During the review.
    session, runner, operator = consensus()
    session._reviewer.gate.clear()
    call = asyncio.create_task(session.execute(session.id, "id"))
    await settle()
    operator.vetoed.set()
    result = await call
    assert result.status == "cancelled" and "operator" in result.message
    # While the agent thinks, also at the same moment as its answer.
    for same_moment in (False, True):
        session, runner, operator = consensus(mode="auto")
        offer = await session.execute(session.id, "id")
        await settle()
        operator.vetoed.set()
        if not same_moment:
            await settle()
            assert session.state == "idle"
        result = await session.resolve(session.id, offer.request_id, "proceed")
        if not same_moment:
            assert result.status == "not_pending" and "cancelled" in result.message
        assert runner.commands == ["id"] * (result.status == "completed")
        assert not session.blocked


@scenario
async def test_shutdown_and_lost_clients_in_consensus_mode():
    session, runner, operator = consensus()
    offer = await session.execute(session.id, "id")
    await session.shutdown()
    assert operator.events[-1] == ("finished", "shutting_down")
    late = await session.resolve(session.id, offer.request_id, "proceed")
    assert late.status == "shutting_down" and not runner.commands
    # The client goes away while the operator is being asked.
    session, runner, operator = consensus()
    operator.answer.clear()
    offer = await session.execute(session.id, "id")
    call = asyncio.create_task(session.resolve(session.id, offer.request_id, "proceed"))
    await settle()
    assert session.state == "awaiting_approval"
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    await settle()
    assert operator.withdrawn and not runner.commands and session.state == "idle"


@scenario
async def test_consensus_leaves_commands_outside_the_scope_alone():
    session, runner, operator = consensus("WARN", mode="auto", review_scope="sudo")
    result = await session.execute(session.id, "id")
    assert (result.status, result.review, result.executed) == ("completed", None, None)
    assert session._reviewer.subjects == []


@scenario
async def test_advisory_feedback():
    unused = {"review", "executed", "expires_in_seconds"}
    for outcome in ("PASS", "WARN"):
        for decision in ("approved", "denied"):
            for feedback in (False, True):
                session, runner, operator = make(
                    FakeRunner(RunResult("exited", exit_code=3)),
                    FakeOperator(decision),
                    reviewer=FakeReviewer(outcome, feedback),
                    review_feedback=feedback,
                )
                result = await session.execute(session.id, "id")
                shown = result.model_dump()
                assert not {"may cancel", "agreed"} & set(names(operator))
                if feedback and decision == "approved":
                    assert shown["exit_code"] == 3 and shown["review"]["decision"] == outcome
                    assert shown.keys() & unused == {"review"}
                else:
                    assert not shown.keys() & unused
                refused = await session.resolve(session.id, result.request_id, "proceed")
                assert refused.status == "not_pending"


@scenario
async def test_no_feedback_with_an_uncertain_outcome():
    session, *_ = make(
        FakeRunner(RunResult("timeout")), reviewer=FakeReviewer(feedback=True), review_feedback=True
    )
    result = await session.execute(session.id, "id")
    assert result.remote_state_uncertain and result.review is None
    await session.shutdown()
