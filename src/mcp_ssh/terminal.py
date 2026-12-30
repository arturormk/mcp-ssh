"""The operator's terminal: the log, the approval prompt, and safe display of remote text."""

import asyncio
import os
import termios
import time
import unicodedata
from collections.abc import Callable, Sequence
from itertools import groupby

from .highlight import highlight
from .review import Review
from .session import Decision, ExecuteResult, Request

PREVIEW_LINES = 20
PREVIEW_CHARS = 2000

ROOT = "1;97;41"  # bold white on red

COLORS = {
    "command": "1;32",
    "switch": "33",
    "expansion": "36",
    "operator": "1;35",
    "keyword": "35",
    "comment": "2",
    "long": "2",
}

# Letters and symbols that Unicode does not class as whitespace but that render blank.
_BLANK = frozenset("\u115f\u1160\u2800\u3164\uffa0")


def _is_plain(char: str) -> bool:
    if " " <= char <= "~":
        return True
    if char in "⟨⟩" or char in _BLANK:
        return False
    # Refuse controls, format characters (bidi overrides, zero width), separators, and
    # combining marks, any of which can make text look like something else.
    return unicodedata.category(char)[0] in "LNPS"


def escape(text: str) -> str:
    """Make one line of untrusted text safe to show.

    Anything hidden or active becomes ⟨U+XXXX⟩. The brackets are themselves escaped, so
    the output cannot be mistaken for text that literally contained an escape.
    """
    return "".join(c if _is_plain(c) else f"⟨U+{ord(c):04X}⟩" for c in text)


def _width(char: str) -> int:
    return 2 if unicodedata.east_asian_width(char) in "WF" else 1


def frame(
    text: str,
    columns: int,
    kinds: Sequence[str] = (),
    paint: Callable[[str, str], str] = lambda text, kind: text,
    gutters: str = "│┊",
) -> list[str]:
    """Escape and wrap text behind a gutter: │ starts a real line, ┊ continues a long one.

    Wrapping is done here because the terminal's own wrapping would drop the gutter, and
    padded text could then pose as one of our log lines.

    kinds has one entry per character of text. paint is applied after escaping and wrapping,
    so it changes neither.
    """
    room = max(columns - 13, 20)
    framed = []
    row: list[tuple[str, str]] = []

    def finish(gutter: str) -> None:
        runs = groupby(row, key=lambda cell: cell[1])
        painted = "".join(paint("".join(c for c, _ in run), kind) for kind, run in runs)
        framed.append(f"          {gutter} {painted}")
        row.clear()

    offset = 0
    for line in text.split("\n"):
        gutter, used = gutters[0], 0
        for index, original in enumerate(line, offset):
            kind = kinds[index] if kinds else ""
            for char in escape(original):
                if used + _width(char) > room:
                    finish(gutter)
                    gutter, used = gutters[1], 0
                row.append((char, kind))
                used += _width(char)
        finish(gutter)
        offset += len(line) + 1
    return framed


class Terminal:
    """Implements session.Operator on the controlling terminal."""

    def __init__(self, target: str, *, color: bool = True, reviewer: str = "") -> None:
        # /dev/tty rather than stdin: approval has to come from the actual terminal.
        self._fd = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY | os.O_CLOEXEC)
        self._target = target
        self._color = color
        self._reviewer = reviewer
        self._holding = False
        self._answer: asyncio.Future[str] | None = None
        self._typed = b""
        self._deferred: list[str] = []
        self._dropped = 0

    def start(self) -> None:
        asyncio.get_running_loop().add_reader(self._fd, self._readable)

    def close(self) -> None:
        try:
            asyncio.get_running_loop().remove_reader(self._fd)
        except RuntimeError:
            pass
        os.close(self._fd)

    # Output

    def write(self, text: str) -> None:
        data = text.encode("utf-8", errors="replace")
        try:
            while data:
                data = data[os.write(self._fd, data) :]
        except OSError:
            pass  # the terminal is gone; SIGHUP ends the session

    def style(self, text: str, code: str) -> str:
        return f"\x1b[{code}m{text}\x1b[0m" if self._color else text

    def _line(self, event: str, text: str, code: str) -> str:
        return f"{time.strftime('%H:%M:%S')}  {self.style(f'{event:<8}', code)} {text}\n"

    def log(self, event: str, text: str = "", code: str = "1") -> None:
        line = self._line(event, text, code)
        if self._answer is None and not self._holding:
            self.write(line)
        elif len(self._deferred) < 20:
            # A client must not be able to scroll the command under review off the screen.
            self._deferred.append(line)
        else:
            self._dropped += 1

    def _release(self) -> None:
        """Show what log() held back."""
        self._holding = False
        for line in self._deferred:
            self.write(line)
        if self._dropped:
            self.log("NOTE", f"{self._dropped} further messages not shown")
        self._deferred, self._dropped = [], 0

    def _paint(self, text: str, kind: str) -> str:
        return self.style(text, COLORS[kind]) if kind else text

    def _frame(self, text: str, kinds: Sequence[str] = (), gutters: str = "│┊") -> str:
        try:
            columns = os.get_terminal_size(self._fd).columns or 80  # 0 means unknown
        except OSError:
            columns = 80
        return "".join(line + "\n" for line in frame(text, columns, kinds, self._paint, gutters))

    def _preview(self, name: str, text: str, truncated: bool) -> None:
        if not text:
            return
        shown = "\n".join(text[:PREVIEW_CHARS].split("\n")[:PREVIEW_LINES])
        notes = []
        if len(shown) < len(text.rstrip("\n")):
            notes.append("preview only")
        if truncated:
            notes.append("output limit reached, rest discarded")
        self.log(name, f"({'; '.join(notes)})" if notes else "", "2")
        self.write(self._frame(shown.rstrip("\n").replace("\t", "    ").replace("\r\n", "\n")))

    # Input

    def _readable(self) -> None:
        try:
            data = os.read(self._fd, 4096)
        except OSError:
            data = b""
            asyncio.get_running_loop().remove_reader(self._fd)
        if self._answer is None or self._answer.done():
            return  # typed while nothing was being asked
        self._typed += data
        if not data or b"\n" in data:
            # End of file yields what was typed so far without a newline: never a "yes".
            line = self._typed.decode("utf-8", errors="replace") if data else ""
            self._answer.set_result(line.strip())

    async def _ask(self, prompt: str, *, hold: bool = False) -> str:
        """Return the line typed. hold keeps log() waiting, for when more is to come."""
        # Discard anything typed before the question was on screen.
        termios.tcflush(self._fd, termios.TCIFLUSH)
        self._typed = b""
        self.write(prompt)
        self._answer = asyncio.get_running_loop().create_future()
        answered = False
        try:
            answer = await self._answer
            answered = True
            return answer
        finally:
            if hold:
                self._holding = True
            self._answer = None
            if not answered:
                self.write("\n")
            if not hold:
                self._release()

    # session.Operator

    def requested(self, request: Request) -> None:
        note = "" if request.command.isascii() else "  (contains non-ASCII characters)"
        root = self.style("AS ROOT", ROOT) + "  " if request.sudo else ""
        self.log(
            "REQUEST",
            f"{request.id}  {root}{self._target}  timeout={request.timeout}s{note}",
            "1;36",
        )
        if description := " ".join(request.description.split()):
            # Its own gutter, so that it cannot pass for part of the command.
            self.write("          Agent's description (not verified):\n")
            self.write(self._frame(description, gutters="»»"))
        self.write(self._frame(request.command, highlight(request.command)))

    def reviewing(self, request: Request) -> None:
        self.log("REVIEW", f"{request.id}  {self._reviewer} is reading the command…", "1;34")
        self._holding = True  # keep command, verdict and question together

    def reviewed(self, request: Request, review: Review) -> None:
        facts = f"{request.id}  {self._reviewer}  {review.elapsed:.1f}s"
        digest = f"digest={review.digest[:12]}"
        verdict = review.verdict
        if verdict is None or review.outcome is None:
            badge = self.style(" REVIEW UNAVAILABLE ", ROOT)
            self.write(self._line("REVIEW", f"{facts}  {digest}  {badge}", "1;34"))
            self.write(self._frame(f"Not reviewed: {review.failure}", gutters="◆◆"))
            return
        code = {"PASS": "1;32", "ASK": "1;33", "WARN": ROOT}[review.outcome]
        name = " WARNING " if review.outcome == "WARN" else review.outcome
        self.write(
            self._line(
                "REVIEW",
                f"{facts}  {digest}  {self.style(name, code)}  {verdict.risk} risk",
                "1;34",
            )
        )
        lines = [
            f"Mission {verdict.mission_fit}; privilege {verdict.privilege}; "
            f"description {verdict.description_match}",
            f"Effects: {', '.join(verdict.effects) or 'none given'}",
        ]
        if review.raised:
            lines.append(f"Raised to {review.outcome}: {', '.join(review.raised)}")
        lines += [f"Uncertain: {text}" for text in verdict.uncertainties]
        lines.append(verdict.summary)
        if review.public:
            lines += [f"For the agent: {text}" for text in review.public.observations]
        if review.suppressed:
            lines.append(f"Observations withheld from the agent: {review.suppressed}")
        # One line each, behind a gutter of their own: the reviewer may be repeating the client.
        text = "\n".join(" ".join(line.split()) for line in lines)
        self.write(self._frame(text, gutters="◆◆"))
        if review.outcome == "WARN":
            self.write("\a")

    async def veto(self, request: Request, seconds: float | None) -> None:
        if seconds is not None:
            text = f"{request.id}  the agent has the review and must confirm within {seconds:g}s"
            self.write(self._line("WAITING", text, "1;34"))
        prompt = self.style("          Type 'c' to cancel this request: ", "2")
        while (await self._ask(prompt, hold=True)).lower() not in ("c", "cancel"):
            pass

    def agreed(self, request: Request) -> None:
        self.write(self._line("AGREED", f"{request.id}  both agents want to run this", "1;34"))

    async def approve(self, request: Request, timeout: float) -> Decision:
        prompt = self.style(f"          Execute {request.id}", "1;33")
        if request.sudo:
            prompt += " " + self.style("AS ROOT", ROOT)
        prompt += self.style("? [y/N] ", "1;33")
        if request.uses_sudo:
            prompt = "\a" + prompt  # ring the terminal bell
        try:
            async with asyncio.timeout(timeout):
                answer = await self._ask(prompt)
        except TimeoutError:
            return "timeout"
        return "approved" if answer.lower() in ("y", "yes") else "denied"

    def started(self, request: Request) -> None:
        self._release()
        self.log("START", request.id)

    def finished(self, request: Request, result: ExecuteResult) -> None:
        self._release()
        elapsed = f"elapsed={result.duration_ms / 1000:.2f}s"
        if result.status == "completed":
            code = "1;32" if result.exit_code == 0 else "1;33"
            self.log("EXIT", f"{request.id}  status={result.exit_code}  {elapsed}", code)
        else:
            self.log(result.status.upper(), f"{request.id}  {elapsed}", "1;31")
            if result.status not in ("denied", "approval_timeout"):
                self.write(self._frame(result.message))
        if result.review:
            count = len(result.review.observations)
            self.log("FEEDBACK", f"{request.id}  review returned, observations={count}", "2")
        self._preview("STDOUT", result.stdout, result.stdout_truncated)
        self._preview("STDERR", result.stderr, result.stderr_truncated)

    def refused(self, result: ExecuteResult) -> None:
        self.log("REFUSED", f"{result.request_id}  {result.status}", "1;31")

    async def acknowledge(self, request: Request) -> None:
        self.log("BLOCKED", "Check the remote machine, then allow further commands.", "1;31")
        prompt = self.style(f"          Type 'ack' to clear {request.id}: ", "1;33")
        while (await self._ask(prompt)).lower() != "ack":
            pass
        self.log("CLEARED", request.id)
