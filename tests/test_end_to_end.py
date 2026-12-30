"""The installed command in a pseudo-terminal, the official MCP client, and real ssh."""

import asyncio
import json
import os
import pty
import re
import select
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx2
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

CLI = Path(sys.executable).with_name("mcp-ssh")


class Console:
    """An mcp-ssh process with a pseudo-terminal as its controlling terminal."""

    def __init__(self, port, args, env):
        self.url = f"http://127.0.0.1:{port}/mcp"
        self.output = ""
        self.everything = ""
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            os.execve(CLI, [str(CLI), *args, "--listen-port", str(port)], env)
        self.status = None

    def pump(self, seconds=0.0):
        while select.select([self.fd], [], [], seconds)[0]:
            try:
                data = os.read(self.fd, 65536)
            except OSError:
                return
            if not data:
                return
            self.output += data.decode(errors="replace")
            self.everything += data.decode(errors="replace")

    def expect(self, pattern, timeout=15):
        deadline = time.monotonic() + timeout
        while not (match := re.search(pattern, self.output)):
            assert time.monotonic() < deadline, f"no {pattern!r} in:\n{self.output}"
            self.pump(0.05)
        self.output = self.output[match.end() :]
        return match

    async def expect_async(self, pattern):
        return await asyncio.to_thread(self.expect, pattern)

    def type(self, text):
        os.write(self.fd, text.encode())

    def wait(self, timeout=10):
        deadline = time.monotonic() + timeout
        while self.status is None:
            self.pump(0.05)
            pid, status = os.waitpid(self.pid, os.WNOHANG)
            if pid:
                self.status = os.waitstatus_to_exitcode(status)
            assert time.monotonic() < deadline, self.output
        return self.status

    def close(self):
        if self.status is None:
            os.kill(self.pid, signal.SIGKILL)
            os.waitpid(self.pid, 0)
        os.close(self.fd)


@pytest.fixture
def launch(ssh_server, free_port, tmp_path):
    # The CLI has no option to relax host key handling, so the test host key is supplied
    # by a wrapper that is found first on PATH.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    wrapper = bin_dir / "ssh"
    wrapper.write_text(
        "#!/bin/sh\n"
        f'exec {shutil.which("ssh")} -o UserKnownHostsFile={ssh_server.known_hosts} "$@"\n'
    )
    wrapper.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "NO_COLOR": "1"}
    consoles = []

    def start(*args, user="tester", ready=True):
        console = Console(
            free_port,
            [f"{user}@127.0.0.1", "--port", str(ssh_server.port),
             "--identity-file", str(ssh_server.identity), *args],
            env,
        )  # fmt: skip
        consoles.append(console)
        if ready:
            console.expect("Press Ctrl\\+C to revoke access")
        return console

    yield start
    for console in consoles:
        console.close()


def auth_headers():
    done = subprocess.run([CLI, "auth-headers"], capture_output=True, text=True)
    return json.loads(done.stdout) if done.returncode == 0 else None


def with_client(console, test):
    async def go():
        async with httpx2.AsyncClient(headers=auth_headers(), timeout=30) as http:
            async with streamable_http_client(console.url, http_client=http) as streams:
                async with ClientSession(streams[0], streams[1]) as client:
                    await client.initialize()
                    await test(client)

    asyncio.run(asyncio.wait_for(go(), 40))


async def call(client, name, **arguments):
    result = await client.call_tool(name, arguments)
    assert not result.is_error, result
    return result.structured_content


def test_confirm_mode(launch):
    console = launch()

    async def test(client):
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        assert set(tools) == {"session_info", "execute"}
        assert tools["session_info"].annotations.read_only_hint is True
        assert tools["execute"].annotations.read_only_hint is False
        assert tools["execute"].annotations.destructive_hint is True
        assert tools["execute"].annotations.idempotent_hint is False

        info = await call(client, "session_info")
        assert (info["user"], info["ip"], info["state"]) == ("tester", "127.0.0.1", "idle")
        assert (info["approval_mode"], info["blocked"]) == ("confirm", False)

        async def execute(command, answer):
            console.type("y\n")  # typed ahead of the question, so it must not count
            await asyncio.sleep(0.2)
            pending = asyncio.create_task(
                call(client, "execute", session_id=info["session_id"], command=command)
            )
            await console.expect_async(r"Execute \w+\? \[y/N\] ")
            assert (await call(client, "session_info"))["state"] == "awaiting_approval"
            busy = await call(client, "execute", session_id=info["session_id"], command="id")
            assert busy["status"] == "busy"
            console.type(answer)
            return await pending

        result = await execute("echo hello | tr a-z A-Z; printf '\\033[2J' >&2", "y\n")
        assert (result["status"], result["stdout"]) == ("completed", "HELLO\n")
        await console.expect_async(r"EXIT .* status=0")
        await console.expect_async("HELLO")
        await console.expect_async(r"⟨U\+001B⟩\[2J")
        for answer in ("\n", "n\n", "yep\n", "\x04"):
            assert (await execute("echo hello", answer))["status"] == "denied"

    with_client(console, test)
    token = auth_headers()["Authorization"].split()[1]
    assert token not in console.output
    console.type("\x03")
    assert console.wait() == 0
    assert "Access revoked" in console.output
    assert auth_headers() is None


def test_auto_mode_timeout_and_acknowledgement(launch):
    console = launch("--auto")

    async def test(client):
        session_id = (await call(client, "session_info"))["session_id"]

        async def execute(command, **more):
            return await call(client, "execute", session_id=session_id, command=command, **more)

        assert (await execute("exit 7"))["exit_code"] == 7
        assert (await execute("sleep 5", timeout_seconds=1))["status"] == "timeout"
        await console.expect_async("Type 'ack'")
        assert (await execute("id"))["status"] == "blocked"
        console.type("y\n")
        await console.expect_async("Type 'ack'")
        console.type("ack\n")
        await console.expect_async("CLEARED")
        assert (await execute("echo again"))["stdout"] == "again\n"
        rejected = await client.call_tool(
            "execute", {"session_id": session_id, "command": "id", "timeout_seconds": "5"}
        )
        assert rejected.is_error

    with_client(console, test)


def test_auto_mode_is_announced(launch):
    console = launch("--auto", ready=False)
    console.expect("AUTO: commands run WITHOUT asking you, except sudo")


def test_sudo_in_auto_mode(launch, ssh_server):
    console = launch("--auto", "--sudo", ready=False)
    console.expect("sudo password for .*: ")
    console.type("wrong\n")
    console.expect("remote: sudo: wrong password")
    console.expect("sudo password for .*: ")
    console.type(ssh_server.sudo_password + "\n")
    console.expect("Sudo: +enabled")
    console.expect("Press Ctrl\\+C to revoke access")

    async def test(client):
        info = await call(client, "session_info")
        assert info["sudo_available"] and info["approval_mode"] == "auto"

        async def execute(command, **more):
            return await call(
                client, "execute", session_id=info["session_id"], command=command, **more
            )

        assert (await execute("echo plain"))["stdout"] == "plain\n"  # not asked
        for answer, status, stdout in (("n\n", "denied", ""), ("y\n", "completed", "0\n")):
            pending = asyncio.create_task(
                execute("id -u", sudo=True, description="Show\nthe \x1b[2J user │ rm")
            )
            await console.expect_async(
                r"AS ROOT .*\r\n +Agent's description \(not verified\):\r\n"
                r" +» Show the ⟨U\+001B⟩\[2J user │ rm\r\n +│ id -u\r\n"
            )
            await console.expect_async(r"\x07 +Execute \w+ AS ROOT\? \[y/N\] ")
            console.type(answer)
            result = await pending
            assert (result["status"], result["stdout"]) == (status, stdout)
        pending = asyncio.create_task(execute("echo sudo"))
        await console.expect_async(r"Execute \w+\? \[y/N\] ")
        console.type("n\n")
        assert (await pending)["status"] == "denied"

    with_client(console, test)
    console.type("\x03")
    assert console.wait() == 0
    assert ssh_server.sudo_password not in console.everything


def test_sudo_gives_up(launch):
    console = launch("--sudo", ready=False)
    for _ in range(3):
        console.expect("sudo password for .*: ")
        console.type("wrong\n")
    assert console.wait() == 1
    assert "did not accept" in console.output


def test_sudo_prompt_can_be_cancelled(launch):
    console = launch("--sudo", ready=False)
    console.expect("sudo password for .*: ")
    console.type("\x03")
    assert console.wait() == 1
    assert "cancelled" in console.output and "Traceback" not in console.output


def test_ctrl_c_while_running(launch):
    console = launch("--auto")

    async def test(client):
        session_id = (await call(client, "session_info"))["session_id"]
        pending = asyncio.create_task(
            call(client, "execute", session_id=session_id, command="sleep 5")
        )
        await console.expect_async("START")
        await asyncio.sleep(0.5)
        console.type("\x03")
        result = await pending
        assert result["status"] == "shutting_down" and result["remote_state_uncertain"]

    try:
        with_client(console, test)
    except* Exception as group:  # the client may object to the connection closing under it
        assert not group.subgroup(AssertionError), group
    assert console.wait() == 0


def test_http_requests_without_authority_are_rejected(launch):
    console = launch()
    good = auth_headers()
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    for method in ("GET", "POST", "DELETE", "OPTIONS"):
        for headers, status in [
            ({}, 401),
            ({"Authorization": "Bearer wrong"}, 401),
            ({"Authorization": good["Authorization"].replace("Bearer", "Basic")}, 401),
            ({**good, "Origin": "https://evil.example"}, 403),
            ({**good, "Origin": "null"}, 403),
            ({**good, "Host": "evil.example"}, 421),
        ]:
            response = httpx2.request(method, console.url, headers=headers, json=body)
            assert response.status_code == status, (method, headers)
            assert "access-control-allow-origin" not in response.headers
    console.expect("REJECTED")


def test_listens_on_loopback_only(launch):
    console = launch()
    port = int(console.url.split(":")[2].split("/")[0])
    listeners = [
        line.split()[1]
        for table in ("/proc/net/tcp", "/proc/net/tcp6")
        for line in Path(table).read_text().splitlines()[1:]
        if line.split()[3] == "0A" and line.split()[1].endswith(f":{port:04X}")
    ]
    assert listeners == [f"0100007F:{port:04X}"]


def test_restart_invalidates_everything(launch):
    first = launch("--auto")
    old_headers = auth_headers()
    old_session = None

    async def remember(client):
        nonlocal old_session
        old_session = (await call(client, "session_info"))["session_id"]

    with_client(first, remember)

    second = launch(ready=False)
    assert second.wait() == 1
    assert "already running" in second.output
    assert auth_headers() == old_headers

    first.type("\x03")
    assert first.wait() == 0
    third = launch("--auto", user="other")
    assert auth_headers() != old_headers
    assert httpx2.post(third.url, headers=old_headers, json={}).status_code == 401

    async def stale(client):
        info = await call(client, "session_info")
        assert info["user"] == "other" and info["session_id"] != old_session
        result = await call(client, "execute", session_id=old_session, command="id")
        assert result["status"] == "wrong_session"

    with_client(third, stale)


def test_occupied_port(launch, free_port):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", free_port))
        sock.listen()
        console = launch(ready=False)
        assert console.wait() == 1
        assert "cannot listen" in console.output
