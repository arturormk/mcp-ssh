"""The real OpenSSH client against a loopback test server."""

import asyncio
import time

import asyncssh
import pytest


def run(runner, command, timeout=15, interrupt_after=None, **kwargs):
    async def go():
        interrupt = asyncio.Event()
        if interrupt_after:
            asyncio.get_running_loop().call_later(interrupt_after, interrupt.set)
        return await runner.run(command, timeout, interrupt, **kwargs)

    return asyncio.run(go())


def test_argv_binds_the_target(make_runner):
    argv = make_runner().argv("-oProxyCommand=evil; $(id)", "/log")
    assert argv[-3:] == ["--", "127.0.0.1", "-oProxyCommand=evil; $(id)"]
    assert argv[argv.index("-l") + 1] == "tester"
    assert argv[1:3] == ["-F", "/dev/null"]
    assert {"BatchMode=yes", "StrictHostKeyChecking=yes", "ForwardAgent=no"} <= set(argv)


def test_output_and_exit_status(make_runner, tmp_path):
    result = run(make_runner(), "echo out; echo err >&2; exit 3")
    assert (result.reason, result.exit_code) == ("exited", 3)
    assert (result.stdout, result.stderr) == ("out\n", "err\n")
    assert not list(tmp_path.glob("ssh-*.log"))


def test_shell_syntax_is_left_to_the_remote_shell(make_runner):
    command = "printf '%s|' \"a  b\" 'é $HOME' | tr a-z A-Z\necho \"$((6 * 7))\" # done"
    assert run(make_runner(), command).stdout == "A  B|é $HOME|42\n"


def test_command_cannot_add_ssh_options(make_runner, tmp_path):
    marker = tmp_path / "marker"
    result = run(make_runner(), f"-oProxyCommand=touch {marker}")
    assert result.reason == "exited" and result.exit_code != 0
    assert not marker.exists()


def test_invalid_utf8(make_runner):
    assert run(make_runner(), r"printf 'a\377b'").stdout == "a\ufffdb"


def test_excess_output_is_drained(make_runner):
    result = run(
        make_runner(stdout_limit=1001, stderr_limit=10),
        "yes é | head -c 3000000; yes e | head -c 3000000 >&2; exit 4",
    )
    assert result.exit_code == 4
    assert result.stdout_truncated and result.stderr_truncated
    assert len(result.stdout.encode()) <= 1001 and "\ufffd" not in result.stdout
    assert len(result.stderr) == 10


def test_output_exactly_at_limit_is_not_truncated(make_runner):
    result = run(make_runner(stdout_limit=5), "printf 12345")
    assert (result.stdout, result.stdout_truncated) == ("12345", False)


def test_timeout_keeps_partial_output(make_runner):
    started = time.monotonic()
    result = run(make_runner(), "echo begun; sleep 5", timeout=1)
    assert (result.reason, result.exit_code, result.stdout) == ("timeout", None, "begun\n")
    assert time.monotonic() - started < 4


def test_interrupt(make_runner):
    assert run(make_runner(), "sleep 5", interrupt_after=0.5).reason == "interrupted"


def test_exit_255_is_ambiguous(make_runner):
    result = run(make_runner(), "exit 255")
    assert (result.reason, result.exit_code) == ("ssh_error", 255)


def test_nothing_listening(make_runner, free_port):
    result = run(make_runner(port=free_port), "true")
    assert result.reason == "connection_failed"
    assert "refused" in result.diagnostics


def test_unknown_host_key(make_runner, tmp_path):
    known_hosts = tmp_path / "empty"
    known_hosts.touch()
    result = run(make_runner(known_hosts=known_hosts), "true")
    assert result.reason == "connection_failed"
    assert "Host key verification failed" in result.diagnostics
    assert known_hosts.read_text() == ""


def test_rejected_key(make_runner, tmp_path):
    key = tmp_path / "other"
    asyncssh.generate_private_key("ssh-ed25519").write_private_key(str(key))
    key.chmod(0o600)
    result = run(make_runner(identity_file=key), "true")
    assert result.reason == "connection_failed"
    assert "Permission denied" in result.diagnostics


@pytest.mark.parametrize("ssh", ["/nonexistent/ssh", "/dev/null"])
def test_spawn_failure(make_runner, ssh):
    runner = make_runner()
    runner._ssh = ssh
    assert run(runner, "true").reason == "spawn_failed"


def test_ipv6(make_runner, ssh_server):
    if not ssh_server.ipv6:
        pytest.skip("no IPv6 loopback")
    assert run(make_runner(ip="::1"), "echo six").stdout == "six\n"


def test_sudo(make_runner, ssh_server):
    runner = make_runner()
    assert run(runner, "id -u", sudo=True).reason == "spawn_failed"  # no password yet
    runner.sudo_password = ssh_server.sudo_password.encode()
    command = "id -u; printf '%s|' 'a\\\\b' \"it's\"; echo err >&2; exit 5 # done"
    result = run(runner, command, sudo=True)
    assert (result.exit_code, result.stdout, result.stderr) == (5, "0\na\\\\b|it's|", "err\n")
    assert run(runner, "id -u").stdout != "0\n"
    runner.sudo_password = b"wrong"
    result = run(runner, "echo ran", sudo=True)
    assert (result.exit_code, result.stdout) == (1, "")


@pytest.mark.parametrize("nopasswd", [False, True])
def test_sudo_password_does_not_reach_the_command(make_runner, ssh_server, nopasswd):
    runner = make_runner()
    runner.sudo_password = ssh_server.sudo_password.encode()
    marker = ssh_server.fake_sudo.with_name("fake-sudo.nopasswd")
    if nopasswd:
        marker.touch()
    try:
        assert run(runner, "cat; echo end", sudo=True).stdout == "end\n"
    finally:
        marker.unlink(missing_ok=True)
    assert ssh_server.sudo_password not in " ".join(runner.argv("id", "/log", stdin=True))
