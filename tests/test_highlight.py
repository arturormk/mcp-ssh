import random
import re
from itertools import groupby

import pytest

from mcp_ssh.highlight import highlight
from mcp_ssh.terminal import frame

LONG = "x" * 50


def marked(command, *kinds):
    """The marked stretches of text, in order."""
    runs = groupby(zip(command, highlight(command), strict=True), key=lambda pair: pair[1])
    return [
        text for kind, run in runs if kind in kinds and (text := "".join(c for c, _ in run)).strip()
    ]


@pytest.mark.parametrize(
    "command, commands",
    [
        ("ls -la /tmp | grep x && /bin/rm -f y; id", ["ls", "grep", "/bin/rm", "id"]),
        ("echo 'a; rm b' \"c | rm d\" e\\;rm", ["echo"]),
        ("echo a#b # ; rm x\nid", ["echo", "id"]),
        (f'echo "{LONG} $(rm x) `id`"', ["echo", "rm", "id"]),
        ("echo '$(rm x)' \"\\$(rm x)\"", ["echo"]),
        ("A=1 B='x y' make all", ["make"]),
        ("2>/dev/null >out cat <in", ["cat"]),
        ("if true; then id; else ls; fi", ["true", "id", "ls"]),
        ("for f in a b; do rm $f; done", ["rm"]),
        ("echo $(case x in a|b) id;; *) ls;; esac) end", ["echo", "id", "ls"]),
        ("(cd /; ls) & { id; }", ["cd", "ls", "id"]),
        ("sudo -u bob -- env X=1 timeout -k 5 10 dd if=a", ["sudo", "env", "timeout", "dd"]),
        ("find . -name x -exec rm {} \\;", ["find", "rm"]),
        ("bash -c 'cd /; rm -rf x' name", ["bash", "cd", "rm"]),
        ("cat <<E; id\nrm x $(ls)\nE\ndf", ["cat", "id", "ls", "df"]),
        ("cat <<'E'\nrm x $(ls)\nE\ndf", ["cat", "df"]),
        ("echo $((1 + (2))) ${x:-$(id)}", ["echo", "id"]),
        ("'rm' x; r\"m\" y", ["'rm'", 'r"m"']),
    ],
)
def test_commands(command, commands):
    assert marked(command, "command") == commands


def test_switches():
    command = "tar -xzf a --dir=/b '-v' - -- -c; ls \"-l\""
    assert marked(command, "switch") == ["-xzf", "--dir", "'-v'", "--", '"-l"']


def test_only_long_words_are_subdued():
    assert marked("rm -rf '/home/a b'", "long") == []
    assert marked(f"curl -H 'A: {LONG}' {LONG}", "long") == [f"'A: {LONG}'", LONG]
    assert marked(f'echo "{LONG}$(rm {"y" * 9} -f)"', "long") == [f'"{LONG}', '"']
    for code in (f"sh -c 'echo {LONG}; rm x'", f'bash -c "rm {LONG}"', f'eval "rm {LONG}"'):
        assert "rm" not in "".join(marked(code, "long"))


@pytest.mark.parametrize(
    "command",
    ["echo 'a", 'rm "a', "a $(b", "a )", "cat <<E\nx", "a $'b\\'c'", "a `b \\`c\\``", "$(" * 8000],
)
def test_doubtful_syntax_is_left_unmarked(command):
    assert set(highlight(command)) == {""}


def test_color_never_changes_the_text():
    rng = random.Random(1)
    parts = [*" \n\t;&|()<>'\"\\$`#{}=-x\x1b日", "$(", "${", "$((", "<<E", "\nE\n", "case ", " in ",
             "esac", "sudo ", "sh -c ", "find ", "-exec ", "eval ", LONG]  # fmt: skip
    for _ in range(20000):
        text = "".join(rng.choices(parts, k=rng.randrange(1, 16)))
        kinds = highlight(text)
        assert len(kinds) == len(text)
        painted = frame(text, 60, kinds, lambda t, kind: f"\x1b[{kind}m{t}\x1b[0m")
        assert [re.sub(r"\x1b\[\w*m", "", row) for row in painted] == frame(text, 60)
