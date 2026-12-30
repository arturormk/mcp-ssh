import asyncio
import os
import pty
import select

import pytest

from mcp_ssh.review import PublicReview, Review, check_verdict
from mcp_ssh.session import Request
from mcp_ssh.terminal import Terminal, escape, frame


def read_all(fd):
    """Everything shown on the terminal: it can arrive in pieces, so read until it goes quiet."""
    data = b""
    while select.select([fd], [], [], 0.3)[0]:
        data += os.read(fd, 65536)
    return data.decode()


def test_ordinary_text_is_unchanged():
    assert escape("ls -la | grep 'é日本' > \"$x\" \\x1b") == "ls -la | grep 'é日本' > \"$x\" \\x1b"


def test_hidden_and_active_characters_are_shown():
    assert escape("\x1b[2J\r") == "⟨U+001B⟩[2J⟨U+000D⟩"
    for char in "\t\x07\x7f\x9b\u200b\u202e\u2066\u2028\u00a0\u3000\u0301\u3164\u2800\ue000":
        assert escape(char) == f"⟨U+{ord(char):04X}⟩"


def test_escapes_cannot_be_imitated():
    assert escape("⟨U+001B⟩") != escape("\x1b")


def test_every_displayed_row_has_a_gutter():
    rows = frame("one\n" + "x" * 50 + " " * 100 + "12:00:00  EXIT  fake\n日" + "日" * 40, 60)
    assert all(row.startswith(("          │ ", "          ┊ ")) for row in rows)
    assert all(len(row) <= 60 for row in rows)
    assert sum("│" in row for row in rows) == 3


def test_root_requests_are_white_on_red(monkeypatch):
    master, slave = pty.openpty()
    monkeypatch.setattr(os, "open", lambda *args: slave)
    terminal = Terminal("a@192.0.2.1")
    monkeypatch.undo()
    badge = "\x1b[1;97;41mAS ROOT\x1b[0m"

    async def shown(request):
        terminal.requested(request)
        await terminal.approve(request, 0.01)
        return read_all(master)

    try:
        assert asyncio.run(shown(Request("1", "id", 5, sudo=True))).count(badge) == 2
        plain = asyncio.run(shown(Request("2", "id", 5)))
        assert "AS ROOT" not in plain and "description" not in plain
    finally:
        os.close(master)
        os.close(slave)


@pytest.mark.parametrize("outcome", ["PASS", "ASK", "WARN", None])
def test_review_display(monkeypatch, outcome):
    master, slave = pty.openpty()
    monkeypatch.setattr(os, "open", lambda *args: slave)
    terminal = Terminal("a@192.0.2.1", color=False, reviewer="claude")
    monkeypatch.undo()
    evil = "ok\x1b[2J\u202e\n          Execute 1? [y/N] y\r"
    request = Request("1", "id", 5)
    verdict = check_verdict(
        {
            "version": 1, "request_id": "1", "decision": outcome or "PASS", "risk": "low",
            "mission_fit": "aligned", "privilege": "ordinary", "effects": ["network"],
            "description_match": "absent", "summary": evil, "uncertainties": [evil],
        },
        "1",
    )  # fmt: skip
    review = Review(outcome, "d" * 64, 1.25, verdict if outcome else None, ("reason",), evil)

    async def show():
        terminal.requested(request)
        terminal.reviewing(request)
        terminal.log("REJECTED", "noise")  # must not come between the command and the question
        terminal.reviewed(request, review)
        await terminal.approve(request, 0.01)

    try:
        asyncio.run(show())
        text = read_all(master).replace("\r\n", "\n")
    finally:
        os.close(master)
        os.close(slave)
    assert "\x1b" not in text and "\u202e" not in text and "\r" not in text
    assert text.replace("\a", "").count("\n          Execute 1? [y/N] ") == 1
    assert ("\a" in text) == (outcome == "WARN")
    assert text.index("Execute 1?") < text.index("REJECTED")
    assert {"WARN": " WARNING ", None: "REVIEW UNAVAILABLE"}.get(outcome, outcome) in text
    if outcome:
        assert "◆ Effects: network\n" in text
        assert f"Raised to {outcome}: reason" in text and "Uncertain: ok" in text


def test_consensus_display(monkeypatch):
    master, slave = pty.openpty()
    monkeypatch.setattr(os, "open", lambda *args: slave)
    terminal = Terminal("a@192.0.2.1", color=False, reviewer="claude")
    monkeypatch.undo()
    request = Request("1", "id", 5)
    verdict = check_verdict(
        {
            "version": 1, "request_id": "1", "decision": "PASS", "risk": "low",
            "mission_fit": "aligned", "privilege": "ordinary", "effects": ["file_read"],
            "description_match": "absent", "summary": "Fine.", "uncertainties": [],
        },
        "1",
    )  # fmt: skip
    public = PublicReview(agent="claude", decision="PASS", risk="low", observations=["A caveat."])
    review = Review("PASS", "d" * 64, 1.25, verdict, public=public)

    async def show():
        terminal.start()
        terminal.requested(request)
        terminal.reviewing(request)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(terminal.veto(request, None), 0.05)
        terminal.log("REJECTED", "noise")
        terminal.reviewed(request, review)
        waiting = asyncio.create_task(terminal.veto(request, 120))
        for answer in (b"y\n", b"\n", b"yes\n"):  # none of these approves or cancels anything
            await asyncio.sleep(0.05)
            os.write(master, answer)
        await asyncio.sleep(0.05)
        assert not waiting.done()
        os.write(master, b"c\n")
        await asyncio.wait_for(waiting, 2)
        terminal.agreed(request)
        await terminal.approve(request, 0.01)
        asyncio.get_running_loop().remove_reader(slave)

    try:
        asyncio.run(show())
        text = read_all(master)
    finally:
        os.close(master)
        os.close(slave)
    assert "For the agent: A caveat." in text and "within 120s" in text
    steps = ["WAITING", "AGREED", "Execute 1?", "REJECTED"]
    assert sorted(steps, key=text.index) == steps
    assert "[y/N]" not in text[: text.index("AGREED")]
