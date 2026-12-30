"""Marks the parts of a shell command so that the terminal can color them.

This follows sh's own rules for quoting, expansion, comments and here-documents, because
subduing the wrong text could hide what a command does. Code nested in strings stays marked
as code. Where shells disagree or the syntax is broken, nothing is marked at all.
"""

import re

LONG = 40  # words longer than this are subdued

_SPECIAL = " \t\n;&|()<>"
_REDIRECT = re.compile(r"<<<|<<-|<<|<&|>&|>>|>\||<>|<|>")
_NAME = re.compile(r"\w+|[@*#?$!-]", re.ASCII)
_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*\+?=", re.ASCII)
# The quotes are allowed because sh removes them: "-rf" is as much a switch as -rf.
_SWITCH = re.compile(r"""['"\\]*-[-\w?][-\w?'"\\]*""", re.ASCII)
_OPENERS = frozenset("if then else elif do while until ! {".split())
_CLOSERS = frozenset("fi done esac }".split())
_SHELLS = frozenset("sh bash dash zsh ksh".split())
_FIND_EXEC = frozenset("-exec -execdir -ok -okdir".split())
# Commands that run another one: the switches that take a separate value, and the number
# of operands that come before the command.
_WRAPPERS: dict[str, tuple[str, int]] = {
    "sudo": ("ugpChDRTtr", 0),
    "doas": ("uC", 0),
    "env": ("uC", 0),
    "exec": ("a", 0),
    "command": ("", 0),
    "nohup": ("", 0),
    "setsid": ("", 0),
    "time": ("fo", 0),
    "nice": ("n", 0),
    "ionice": ("cnp", 0),
    "stdbuf": ("ioe", 0),
    "timeout": ("ks", 1),
    "chroot": ("", 1),
    "xargs": ("IEdLnPsa", 0),
}
_LONG_WITH_VALUE = frozenset("--user --group --signal --kill-after --adjustment --unset".split())


class _Unsure(Exception):
    pass


def highlight(command: str) -> list[str]:
    """Return a kind for each character: command, switch, expansion, operator, keyword,
    comment, long, or "" for ordinary text."""
    try:
        return _Lexer(command).run()
    except (_Unsure, RecursionError):
        return [""] * len(command)


class _Lexer:
    def __init__(self, text: str) -> None:
        self.text = text
        self.at = 0
        self.kinds: list[str | None] = [None] * len(text)  # None: not decided yet

    def run(self) -> list[str]:
        self._script("")
        return [kind or "" for kind in self.kinds]

    def _peek(self, length: int = 1) -> str:
        return self.text[self.at : self.at + length]

    def _take(self, length: int, kind: str | None = None) -> None:
        if self.at + length > len(self.text):
            raise _Unsure  # something is unterminated
        if kind is not None:
            self.kinds[self.at : self.at + length] = [kind] * length
        self.at += length

    def _fill(self, start: int, end: int, kind: str) -> None:
        for i in range(start, end):
            if self.kinds[i] is None:
                self.kinds[i] = kind

    def _script(self, closer: str) -> None:
        """Read commands up to the closer, which is left for the caller."""
        want_command = True
        name = ""  # the current command, without its directory
        wrapper: tuple[str, int] | None = None
        skip = 0  # operands of a wrapper still to pass over
        switches = True  # until "--"
        shell_code = False  # the next operand is a script, as after sh -c
        redirect = ""
        heredocs: list[tuple[str, bool, bool, bool]] = []
        cases: list[str] = []  # for each open case: "word", "pattern" or "body"

        while self.at < len(self.text):
            char = self._peek()
            pattern = bool(cases) and cases[-1] == "pattern"
            if char == closer and not (char == ")" and pattern):
                if heredocs or cases:
                    raise _Unsure
                return
            if char in " \t":
                self._take(1)
                continue
            if self._peek(2) == "\\\n":
                self._take(2)
                continue
            if char == "#":
                end = self.text.find("\n", self.at)
                self._take((len(self.text) if end < 0 else end) - self.at, "comment")
                continue
            if char in "<>":
                match = _REDIRECT.match(self.text, self.at)
                assert match
                redirect = match[0]
                self._take(len(redirect), "operator")
                continue
            if char in "\n;&|()":
                if char == "(" and not pattern:
                    self._take(1, "operator")
                    self._script(")")
                    self._take(1, "operator")
                else:
                    if cases and cases[-1] == "body" and self._peek(2) in (";;", ";&"):
                        cases[-1] = "pattern"
                        self._take(1, "operator")
                    elif char == ")":
                        if not pattern:
                            raise _Unsure
                        cases[-1] = "body"
                    self._take(1, "operator")
                    if char == "\n":
                        for heredoc in heredocs:
                            self._heredoc(*heredoc)
                        heredocs = []
                want_command, name, wrapper, skip = True, "", None, 0
                switches, shell_code, redirect = True, False, ""
                continue

            start = self.at
            self._word(closer)
            end = self.at
            raw = self.text[start:end]
            plain = re.sub(r"\\\n|['\"\\]", "", raw)

            if redirect:
                if redirect in ("<<", "<<-"):
                    if "$" in raw or "`" in raw or "\\\n" in raw:
                        raise _Unsure
                    heredocs.append((plain, redirect == "<<-", plain != raw, name in _SHELLS))
                redirect = ""
            elif raw.isdigit() and self._peek() in ("<", ">"):
                self._fill(start, end, "operator")
            elif cases and cases[-1] == "word":
                if raw == "in":
                    self._fill(start, end, "keyword")
                    cases[-1] = "pattern"
            elif pattern:
                if raw == "esac":
                    self._fill(start, end, "keyword")
                    cases.pop()
            elif want_command and wrapper and skip:
                skip -= 1
            elif want_command and wrapper and plain.startswith("-"):
                self._switch(start, end)
                options = wrapper[0]
                if plain in _LONG_WITH_VALUE or (
                    plain[1:2] != "-"
                    and plain[-1] in options
                    and not any(char in options for char in plain[1:-1])
                ):
                    skip += 1
                if plain == "--":
                    wrapper = ("", 0)
            elif want_command and _ASSIGNMENT.match(raw):
                pass
            elif want_command and wrapper and wrapper[1]:
                wrapper = (wrapper[0], wrapper[1] - 1)
            elif want_command and not wrapper and raw in _OPENERS:
                self._fill(start, end, "keyword")
            elif want_command and not wrapper and raw in _CLOSERS | {"for", "case"}:
                self._fill(start, end, "keyword")
                want_command = False
                if raw == "case":
                    cases.append("word")
                elif raw == "esac":
                    if not cases:
                        raise _Unsure
                    cases.pop()
            elif want_command:
                self._fill(start, end, "command")
                name = plain.rsplit("/", 1)[-1]
                wrapper = _WRAPPERS.get(name)
                want_command = wrapper is not None
                shell_code = name == "eval"
            elif shell_code and not (switches and plain.startswith("-")):
                self._code(start, end)
                shell_code = name == "eval"
            elif switches and plain == "--":
                self._fill(start, end, "switch")
                switches = False
            elif switches and _SWITCH.match(raw):
                self._switch(start, end)
                if name in _SHELLS and re.fullmatch(r"-\w*c\w*", plain):
                    shell_code = True
                if name == "find" and plain in _FIND_EXEC:
                    want_command = True
            self._fill(start, end, "long" if end - start > LONG else "")
        if closer or heredocs or cases:
            raise _Unsure

    def _switch(self, start: int, end: int) -> None:
        match = _SWITCH.match(self.text, start, end)
        if match:
            self._fill(start, match.end(), "switch")

    def _code(self, start: int, end: int) -> None:
        """A script passed as an argument. Never subdue it; mark it up if it is verbatim."""
        inner = self.text[start + 1 : end - 1]
        if self.text[start] == "'" == self.text[end - 1] and end - start > 1 and "'" not in inner:
            self.kinds[start + 1 : end - 1] = highlight(inner)
        self._fill(start, end, "")

    def _word(self, closer: str) -> None:
        while self.at < len(self.text):
            char = self._peek()
            if char in _SPECIAL or char == closer:
                return
            if char == "'":
                self._single()
            elif char == '"':
                self._double()
            else:
                self._piece(False)

    def _single(self) -> None:
        end = self.text.find("'", self.at + 1)
        if end < 0:
            raise _Unsure
        self._take(end + 1 - self.at)

    def _double(self) -> None:
        self._take(1)
        while self._peek() != '"':
            self._piece(True)
        self._take(1)

    def _piece(self, quoted: bool) -> None:
        """One character, escape or expansion."""
        char = self._peek()
        if char == "\\":
            self._take(2)
        elif char == "`":
            end = self.text.find("`", self.at + 1)
            if end < 0 or "\\" in self.text[self.at : end]:
                raise _Unsure  # backslashes are processed twice in here
            self._take(1, "operator")
            self._script("`")
            self._take(1, "operator")
        elif char == "$":
            self._dollar(quoted)
        else:
            self._take(1)

    def _dollar(self, quoted: bool) -> None:
        if self._peek(3) == "$((":
            self._take(3, "expansion")
            depth = 2
            while depth:
                char = self._peek()
                if char in ("'", '"'):
                    raise _Unsure
                depth += (char == "(") - (char == ")")
                self._expansion_piece()
        elif self._peek(2) == "$(":
            self._take(2, "operator")
            self._script(")")
            self._take(1, "operator")
        elif self._peek(2) == "${":
            self._take(2, "expansion")
            while (char := self._peek()) != "}":
                if quoted and char in ("'", '"'):
                    raise _Unsure  # the meaning depends on the operator and the shell
                if char == "'":
                    self._single()
                elif char == '"':
                    self._double()
                else:
                    self._expansion_piece()
            self._take(1, "expansion")
        elif self._peek(2) == "$'" and not quoted:
            end = self.text.find("'", self.at + 2)
            if end < 0 or "\\" in self.text[self.at : end]:
                raise _Unsure  # bash and older sh disagree on where this ends
            self._take(end + 1 - self.at)
        elif match := _NAME.match(self.text, self.at + 1):
            # $12 is $1 followed by 2, but that makes no difference worth showing.
            self._take(match.end() - self.at, "expansion")
        else:
            self._take(1)

    def _expansion_piece(self) -> None:
        start = self.at
        self._piece(True)
        self._fill(start, self.at, "expansion")

    def _heredoc(self, delimiter: str, strip: bool, literal: bool, code: bool) -> None:
        start = end = self.at
        while True:
            if end >= len(self.text):
                raise _Unsure
            stop = self.text.find("\n", end)
            stop = len(self.text) if stop < 0 else stop
            line = self.text[end:stop]
            if (line.lstrip("\t") if strip else line) == delimiter:
                break
            end = stop + 1
        if literal and code:
            self.kinds[start:end] = highlight(self.text[start:end])
        while not literal and self.at < end:
            self._piece(True)
        if self.at > end:
            raise _Unsure
        self._fill(start, end, "" if code else "long")
        self.at = end
        self._take(stop - end, "operator")
