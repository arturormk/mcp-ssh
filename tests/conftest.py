import asyncio
import json
import os
import shutil
import socket
import sys
import threading
from types import SimpleNamespace

import asyncssh
import pytest

from mcp_ssh.runner import SUDO, SshRunner
from mcp_ssh.target import Target


@pytest.fixture(autouse=True)
def runtime(tmp_path, monkeypatch):
    """Never touch the real runtime directory: a live session may be using it."""
    directory = tmp_path / "run"
    directory.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(directory))
    return directory


@pytest.fixture
def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


SUDO_PASSWORD = "correct horse"

# Reads one line like sudo -S, then runs the command with an `id` that claims to be root.
FAKE_SUDO = f"""#!/bin/sh
[ -e "$0.nopasswd" ] || {{
    IFS= read -r password
    [ "$password" = "{SUDO_PASSWORD}" ] || {{ echo "sudo: wrong password" >&2; exit 1; }}
}}
while [ "$1" != -- ]; do shift; done
shift
PATH="$(dirname "$0")/rootbin:$PATH" exec "$@"
"""


async def _run_shell(process, fake_sudo):
    child = await asyncio.create_subprocess_exec(
        "/bin/sh",
        "-c",
        process.command.replace(SUDO, str(fake_sudo)),  # never the real one
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    # Not process.redirect(): it loses output that is still queued when exit() is called.
    async def copy(source, sink):
        while data := await source.read(65536):
            sink.write(data)
            await sink.drain()

    async def feed():
        while data := await process.stdin.read(65536):
            child.stdin.write(data)
        child.stdin.close()

    feeding = asyncio.create_task(feed())
    try:
        await asyncio.gather(copy(child.stdout, process.stdout), copy(child.stderr, process.stderr))
        process.exit(await child.wait())
    finally:
        feeding.cancel()
        child._transport.close()  # kills the shell if the client went away


@pytest.fixture(scope="session")
def ssh_server(tmp_path_factory):
    """A throwaway SSH server on loopback, for the real OpenSSH client to talk to."""
    directory = tmp_path_factory.mktemp("ssh")
    host_key = asyncssh.generate_private_key("ssh-ed25519")
    user_key = asyncssh.generate_private_key("ssh-ed25519")
    user_key.write_private_key(str(directory / "id"))
    user_key.write_public_key(str(directory / "authorized"))
    os.chmod(directory / "id", 0o600)

    fake_sudo = directory / "fake-sudo"
    fake_id = directory / "rootbin" / "id"
    fake_id.parent.mkdir()
    fake_sudo.write_text(FAKE_SUDO)
    fake_id.write_text("#!/bin/sh\necho 0\n")
    fake_sudo.chmod(0o755)
    fake_id.chmod(0o755)

    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()

    async def listen(host, port):
        return await asyncssh.listen(
            host,
            port,
            server_host_keys=[host_key],
            authorized_client_keys=str(directory / "authorized"),
            process_factory=lambda process: _run_shell(process, fake_sudo),
            encoding=None,
        )

    def start(host, port):
        return asyncio.run_coroutine_threadsafe(listen(host, port), loop).result(10)

    servers = [start("127.0.0.1", 0)]
    port = servers[0].sockets[0].getsockname()[1]
    try:
        servers.append(start("::1", port))
    except OSError:
        pass  # no IPv6 here; its test is skipped
    public = host_key.export_public_key().decode().strip()
    (directory / "known_hosts").write_text(f"[127.0.0.1]:{port},[::1]:{port} {public}\n")
    yield SimpleNamespace(
        port=port,
        identity=directory / "id",
        known_hosts=directory / "known_hosts",
        ipv6=len(servers) == 2,
        fake_sudo=fake_sudo,
        sudo_password=SUDO_PASSWORD,
    )

    async def stop():
        for server in servers:
            server.close()
            await server.wait_closed()
        tasks = asyncio.all_tasks() - {asyncio.current_task()}
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.sleep(0.1)  # let closed transports finish

    asyncio.run_coroutine_threadsafe(stop(), loop).result(10)
    loop.call_soon_threadsafe(loop.stop)
    thread.join(5)


@pytest.fixture
def make_runner(ssh_server, tmp_path):
    def make(*, ip="127.0.0.1", port=None, known_hosts=None, **kwargs):
        return SshRunner(
            Target("tester", ip, port or ssh_server.port),
            ssh=shutil.which("ssh"),
            log_dir=tmp_path,
            identity_file=kwargs.pop("identity_file", ssh_server.identity),
            extra_options=[f"UserKnownHostsFile={known_hosts or ssh_server.known_hosts}"],
            **kwargs,
        )

    return make


# Stands in for Claude Code. It records how it was started and answers as `answer.json` says.
FAKE_CLAUDE = """#!{python}
import json, os, pathlib, subprocess, sys, time
here = pathlib.Path(__file__).parent
if sys.argv[1:] == ["--version"]:
    print((here / "version").read_text())
    sys.exit()
packet = sys.stdin.read()
request = json.loads(packet)
with open(here / "calls.jsonl", "a") as log:
    log.write(json.dumps(dict(
        argv=sys.argv[1:], env=dict(os.environ), packet=request, pid=os.getpid(),
        cwd=os.getcwd(), files=os.listdir())) + "\\n")
answer = json.loads((here / "answer.json").read_text())
if "raw" in answer:
    print(answer["raw"])
    sys.exit()
if answer.get("sleep"):
    child = subprocess.Popen(["sleep", "60"])
    (here / "child").write_text(str(child.pid))
    time.sleep(60)
verdict = dict(
    version=1, request_id=request["request_id"], decision="PASS", risk="low",
    mission_fit="aligned", privilege="justified" if request["sudo"] else "ordinary",
    effects=["file_read"], description_match="consistent", summary="Looks harmless.",
    uncertainties=[])
verdict.update(answer.get("verdict", dict()))
def show(**event):
    print(json.dumps(event))
show(type="system", subtype="init", tools=answer.get("tools", ["StructuredOutput"]),
     mcp_servers=[])
show(type="assistant", message=dict(content=[
    dict(type="tool_use", name=answer.get("used", "StructuredOutput"), input=verdict)]))
show(type="result", subtype="success", is_error=answer.get("is_error", False),
     structured_output=verdict)
sys.exit(answer.get("exit", 0))
"""


@pytest.fixture
def fake_claude(tmp_path):
    directory = tmp_path / "fake-claude"
    directory.mkdir()
    program = directory / "claude"
    program.write_text(FAKE_CLAUDE.replace("{python}", sys.executable))
    program.chmod(0o755)
    (directory / "version").write_text("2.1.358 (Claude Code)")

    def answer(**settings):
        (directory / "answer.json").write_text(json.dumps(settings))

    def calls():
        log = directory / "calls.jsonl"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    answer()
    return SimpleNamespace(dir=directory, path=program, answer=answer, calls=calls)
