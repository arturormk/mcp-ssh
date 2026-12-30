"""Command line entry point and the life cycle of a foreground session."""

import argparse
import asyncio
import contextlib
import getpass
import json
import logging
import os
import shutil
import signal
import socket
import sys
import time
from collections.abc import Iterator, Sequence
from pathlib import Path

import uvicorn

from . import __version__
from .review import (
    ADAPTERS,
    ReviewConfigError,
    Reviewer,
    find_adapter,
    load_mission,
)
from .runner import RunResult, SshRunner
from .runtime import RuntimeStateError, SessionFiles, read_token
from .server import HOST, PATH, Gate, build_app
from .session import Session
from .target import Target, TargetError, parse_target
from .terminal import Terminal, escape

SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)

SUDO_ATTEMPTS = 3
# Checks for root, and that the login shell passes quoted text on unchanged (fish does not).
SUDO_PROBE = r"id -u; printf '%s\n' 'a\\b'"
SUDO_PROBE_OUTPUT = "0\na\\\\b\n"


class StartupError(Exception):
    pass


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mcp-ssh",
        description="Let an MCP client run commands on one SSH account while you watch. "
        "Access lasts until you press Ctrl+C.",
        epilog="'mcp-ssh auth-headers' prints the running session's HTTP credential as JSON. "
        "It is meant for an MCP client's header helper, not for you to copy.",
        allow_abbrev=False,
    )
    parser.add_argument("target", metavar="USER@IP", help="account and literal IP address")
    parser.add_argument("--port", type=int, default=22, metavar="SSH_PORT", help="default: 22")
    parser.add_argument(
        "--listen-port",
        type=int,
        default=8765,
        metavar="MCP_PORT",
        help="local MCP port on 127.0.0.1 (default: 8765)",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--confirm", action="store_true", help="ask before every command (the default)"
    )
    mode.add_argument(
        "--auto", action="store_true", help="run commands WITHOUT asking, except those using sudo"
    )
    parser.add_argument(
        "--sudo",
        action="store_true",
        help="ask for the remote sudo password now, and let the client request root commands; "
        "each one needs your approval, even with --auto",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=60,
        metavar="SECONDS",
        help="default command timeout (default: 60)",
    )
    parser.add_argument(
        "--max-timeout",
        type=int,
        default=600,
        metavar="SECONDS",
        help="longest timeout a client may request (default: 600)",
    )
    parser.add_argument(
        "--identity-file", type=Path, metavar="PATH", help="private key for ssh to use"
    )
    review = parser.add_argument_group(
        "review",
        "Let a local AI agent read commands first. It can warn you or make --auto ask you; "
        "it cannot approve anything. Commands, descriptions and the mission are sent to its "
        "model provider.",
    )
    review.add_argument(
        "--review",
        choices=["off", "sudo", "all"],
        default="off",
        help="which commands to review; 'sudo' means those with sudo: true (default: off)",
    )
    # These default to None so that using one without --review can be reported.
    review.add_argument("--review-agent", choices=sorted(ADAPTERS), help="which agent to use")
    review.add_argument(
        "--review-agent-path", type=Path, metavar="PATH", help="its program, if not on PATH"
    )
    review.add_argument("--review-model", metavar="ID", help="default: the agent's own default")
    review.add_argument(
        "--mission",
        type=Path,
        metavar="FILE",
        help="what the agent is meant to do and must not do; without it you are asked about "
        "every reviewed command",
    )
    review.add_argument(
        "--review-timeout", type=int, metavar="SECONDS", help="1 to 300 (default: 45)"
    )
    review.add_argument(
        "--review-failure",
        choices=["confirm", "deny"],
        help="if a review does not work, ask you or refuse the command (default: confirm)",
    )
    review.add_argument(
        "--review-mode",
        choices=["advisory", "consensus"],
        help="'consensus' runs a reviewed command only if the review passes and the requesting "
        "agent then confirms; you are asked after that, never instead (default: advisory)",
    )
    review.add_argument(
        "--review-feedback",
        action="store_true",
        default=None,
        help="send the reviewer's observations to the requesting agent with the result; "
        "always on in consensus mode",
    )
    parser.add_argument("--version", action="version", version=f"mcp-ssh {__version__}")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv == ["auth-headers"]:
        return _auth_headers()
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        target = parse_target(args.target, args.port)
        if not 1 <= args.listen_port <= 65535:
            raise StartupError("--listen-port must be between 1 and 65535")
        if not 1 <= args.timeout <= args.max_timeout <= 86400:
            raise StartupError("need 1 <= --timeout <= --max-timeout <= 86400")
        identity = _identity(args.identity_file)
        reviewer = _reviewer(args)
    except (TargetError, StartupError, ReviewConfigError) as error:
        parser.error(str(error))
    try:
        _run(target, identity, reviewer, args)
    except (StartupError, RuntimeStateError) as error:
        print(f"mcp-ssh: {error}", file=sys.stderr)
        return 1
    return 0


def _auth_headers() -> int:
    try:
        token = read_token()
    except RuntimeStateError as error:
        print(f"mcp-ssh: {error}", file=sys.stderr)
        return 1
    print(json.dumps({"Authorization": f"Bearer {token}"}))
    return 0


def _identity(path: Path | None) -> Path | None:
    if path is None:
        return None
    path = path.expanduser().absolute()
    if not path.is_file() or not os.access(path, os.R_OK):
        raise StartupError(f"cannot read identity file {path}")
    if "%" in str(path) or "$" in str(path):
        raise StartupError("identity file path must not contain % or $, which ssh would expand")
    return path


def _reviewer(args: argparse.Namespace) -> Reviewer | None:
    if args.review == "off":
        for name in ("agent", "agent_path", "model", "timeout", "failure", "mode", "feedback"):
            if getattr(args, f"review_{name}") is not None:
                option = f"--review-{name.replace('_', '-')}"
                raise StartupError(f"{option} needs --review sudo or --review all")
        if args.mission is not None:
            raise StartupError("--mission needs --review sudo or --review all")
        return None
    if args.review_agent is None:
        raise StartupError(f"--review needs --review-agent ({', '.join(sorted(ADAPTERS))})")
    if args.review == "sudo" and not args.sudo:
        raise StartupError("--review sudo needs --sudo; without it there is nothing to review")
    consensus = args.review_mode == "consensus"
    if consensus and args.review_failure == "confirm":
        raise StartupError("--review-mode consensus always refuses if a review fails")
    if consensus and args.mission is None:
        raise StartupError("--review-mode consensus needs --mission; without it nothing can pass")
    timeout = 45 if args.review_timeout is None else args.review_timeout
    if not 1 <= timeout <= 300:
        raise StartupError("--review-timeout must be between 1 and 300")
    return Reviewer(
        find_adapter(args.review_agent, args.review_agent_path),
        mission=load_mission(args.mission) if args.mission else None,
        model=args.review_model,
        timeout=timeout,
        feedback=consensus or bool(args.review_feedback),
    )


def _run(
    target: Target, identity: Path | None, reviewer: Reviewer | None, args: argparse.Namespace
) -> None:
    ssh = shutil.which("ssh")
    if ssh is None:
        raise StartupError("the OpenSSH client (ssh) was not found")
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise StartupError("must be started from an interactive terminal")
    # Library log records may quote request data; the operator's log is the terminal.
    logging.getLogger().addHandler(logging.NullHandler())

    files = SessionFiles()
    try:
        with contextlib.closing(_listen(args.listen_port)) as listener:
            runner = SshRunner(target, ssh=ssh, log_dir=files.dir, identity_file=identity)
            if args.sudo:
                try:
                    _unlock_sudo(runner, target)
                except (KeyboardInterrupt, EOFError):
                    raise StartupError("cancelled") from None
            asyncio.run(_serve(target, runner, reviewer, args, files, listener))
    finally:
        files.close()


def _unlock_sudo(runner: SshRunner, target: Target) -> None:
    """Ask for the sudo password and try it. Runs before the event loop takes over Ctrl+C."""

    async def probe() -> RunResult:
        return await runner.run(SUDO_PROBE, 30, asyncio.Event(), sudo=True)

    # We may have been started with SIGINT ignored, as background shell jobs are.
    signal.signal(signal.SIGINT, signal.default_int_handler)
    for _ in range(SUDO_ATTEMPTS):
        password = getpass.getpass(f"sudo password for {target}: ")
        if not password:
            raise StartupError("no sudo password given")
        runner.sudo_password = password.encode(errors="surrogateescape")
        result = asyncio.run(probe())
        if result.reason != "exited":
            raise StartupError(f"sudo check failed ({result.reason}): {escape(result.diagnostics)}")
        if result.exit_code == 0:
            # A login shell's startup files may print something first.
            if result.stdout.endswith(SUDO_PROBE_OUTPUT):
                return
            raise StartupError("sudo check gave unexpected output; is the login shell sh-like?")
        for line in result.stderr[:1000].splitlines():
            print(f"  remote: {escape(line)}", file=sys.stderr)
        if result.exit_code != 1:  # sudo's own failures exit with 1
            raise StartupError(f"could not run sudo there (exit status {result.exit_code})")
    raise StartupError("sudo did not accept the password")


def _listen(port: int) -> socket.socket:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    # On Linux this only skips the wait after a restart; it cannot displace a live listener.
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        listener.bind((HOST, port))
        listener.listen()
    except OSError as error:
        listener.close()
        raise StartupError(f"cannot listen on {HOST}:{port}: {error.strerror}") from None
    return listener


class _Server(uvicorn.Server):
    """Leaves signals to us, since the session has to stop before the listener does."""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


async def _serve(
    target: Target,
    runner: SshRunner,
    reviewer: Reviewer | None,
    args: argparse.Namespace,
    files: SessionFiles,
    listener: socket.socket,
) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in SIGNALS:
        loop.add_signal_handler(sig, stop.set)

    try:
        terminal = Terminal(
            str(target),
            color="NO_COLOR" not in os.environ,
            reviewer=reviewer.adapter.name if reviewer else "",
        )
    except OSError as error:
        raise StartupError(f"no controlling terminal: {error.strerror}") from None
    terminal.start()
    try:
        last_reject = -60.0

        def rejected(reason: str) -> None:
            nonlocal last_reject
            if time.monotonic() - last_reject >= 5:
                last_reject = time.monotonic()
                terminal.log("REJECTED", f"HTTP request: {reason}", "1;31")

        session = Session(
            target,
            runner,
            terminal,
            mode="auto" if args.auto else "confirm",
            sudo_available=args.sudo,
            default_timeout=args.timeout,
            max_timeout=args.max_timeout,
            reviewer=reviewer,
            review_scope="sudo" if args.review == "sudo" else "all",
            deny_on_review_failure=args.review_failure == "deny",
            review_mode=args.review_mode or "advisory",
            review_feedback=bool(args.review_feedback),
        )
        gate = Gate(rejected)
        server = _Server(
            uvicorn.Config(
                build_app(session, gate, args.listen_port),
                log_config=None,
                access_log=False,
                server_header=False,
                proxy_headers=False,
                timeout_graceful_shutdown=2,
            )
        )
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        stopping = asyncio.create_task(stop.wait())
        try:
            while not server.started and not serving.done():
                await asyncio.sleep(0.01)
            if serving.done():
                raise StartupError("the MCP server failed to start")
            files.publish(gate.token)
            _banner(terminal, session, args.listen_port, _review_banner(terminal, reviewer, args))
            await asyncio.wait({serving, stopping}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            gate.revoke()
            files.revoke()
            await session.shutdown()
            server.should_exit = True
            await asyncio.wait({serving}, timeout=6)
            stopping.cancel()
        terminal.log("STOPPED", "Access revoked. Commands that already ran are not undone.")
    finally:
        terminal.close()


def _review_banner(terminal: Terminal, reviewer: Reviewer | None, args: argparse.Namespace) -> str:
    if reviewer is None:
        return "Review:    off (--review enables it)\n"
    adapter, mission = reviewer.adapter, reviewer.mission
    scope = "every command" if args.review == "all" else "commands with sudo: true"
    consensus = args.review_mode == "consensus"
    failure = "refuse" if consensus or args.review_failure == "deny" else "ask you"
    if consensus:
        mode = "CONSENSUS: a reviewed command needs a PASS, then the agent's confirmation"
        mode = terminal.style(mode, "1")
    else:
        mode = "advisory: you decide if the reviewer objects"
    shared = "decision, risk and observations" if reviewer.feedback else "nothing"
    if mission:
        about = f"{escape(str(mission.path))}  sha256={mission.sha256[:16]}"
    else:
        about = terminal.style("none, so you are asked about every reviewed command", "1;33")
    return (
        f"Review:    {scope}, by {adapter.name} {adapter.version}, "
        f"model {reviewer.model or 'CLI default'}\n"
        f"           {escape(adapter.path)}\n"
        f"           limit {reviewer.timeout}s; if a review fails: {failure}\n"
        f"           {mode}\n"
        f"           The requesting agent is told: {shared}\n"
        "           It sees the command text only, not the remote host. A PASS is no guarantee.\n"
        f"           Commands, descriptions and mission go to {adapter.name}'s model provider.\n"
        f"Mission:   {about}\n"
    )


def _banner(terminal: Terminal, session: Session, port: int, review: str) -> None:
    if session.mode == "auto":
        mode = terminal.style(" AUTO: commands run WITHOUT asking you, except sudo ", "1;37;41")
    else:
        mode = "confirm every command"
    sudo = "enabled; asks you every time" if session.sudo_available else "off (--sudo enables it)"
    terminal.write(
        f"{terminal.style('mcp-ssh', '1')} {__version__}\n"
        f"Target:    {terminal.style(str(session.target), '1')}\n"
        f"Session:   {session.id}\n"
        f"Endpoint:  http://{HOST}:{port}{PATH}\n"
        f"Mode:      {mode}\n"
        f"Sudo:      {sudo}\n"
        f"{review}"
        f"State:     ready; SSH login not tested yet. Press Ctrl+C to revoke access.\n\n"
    )
