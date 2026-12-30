import asyncio
import os
import pty

from mcp_ssh.session import Request
from mcp_ssh.terminal import Terminal, escape, frame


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
        return os.read(master, 65536).decode()

    try:
        assert asyncio.run(shown(Request("1", "id", 5, sudo=True))).count(badge) == 2
        plain = asyncio.run(shown(Request("2", "id", 5)))
        assert "AS ROOT" not in plain and "description" not in plain
    finally:
        os.close(master)
        os.close(slave)
