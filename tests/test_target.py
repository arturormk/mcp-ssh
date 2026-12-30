import pytest

from mcp_ssh.cli import main
from mcp_ssh.target import TargetError, parse_target


def test_valid():
    assert str(parse_target("alice@192.0.2.10")) == "alice@192.0.2.10:22"
    assert str(parse_target("a.b-c_d@[2001:db8::1]", 2222)) == "a.b-c_d@[2001:db8::1]:2222"


@pytest.mark.parametrize(
    "text",
    [
        "", "192.0.2.10", "@192.0.2.10", "a@", "a@host.example", "a@localhost",
        "a@192.168.2", "a@192.168.2.256", "a@192.0.2.10:22", "a@2001:db8::1",
        "a@[fe80::1%eth0]", "a@0.0.0.0", "a@224.0.0.1", "root@192.0.2.10",
        "Root@192.0.2.10", "-oProxyCommand=x@192.0.2.10", "a b@192.0.2.10",
        "a\n@192.0.2.10", "a@192.0.2.10\n", "a@-oProxyCommand=x", "a@b@192.0.2.10",
    ],
)  # fmt: skip
def test_invalid(text):
    with pytest.raises(TargetError):
        parse_target(text)


@pytest.mark.parametrize("port", [0, -1, 65536])
def test_invalid_port(port):
    with pytest.raises(TargetError):
        parse_target("a@192.0.2.10", port)


@pytest.mark.parametrize(
    "options",
    [
        ["--auto", "--confirm"],
        ["--timeout", "601"],
        ["--timeout", "0"],
        ["--listen-port", "0"],
        ["--identity-file", "/nonexistent"],
    ],
)
def test_invalid_options(options, capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["a@192.0.2.10", *options])
    assert exit_info.value.code == 2


def test_refuses_to_start_without_a_terminal(capsys):
    assert main(["a@192.0.2.10", "--auto"]) == 1
    assert "interactive terminal" in capsys.readouterr().err
