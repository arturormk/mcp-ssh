import json
import os
from pathlib import Path

import pytest

from mcp_ssh.cli import main
from mcp_ssh.runtime import RuntimeStateError, SessionFiles, _runtime_dir, read_token


def test_credential_life_cycle(runtime, capsys):
    with pytest.raises(RuntimeStateError):
        read_token()
    files = SessionFiles()
    files.publish("secret")
    assert (runtime / "mcp-ssh").stat().st_mode & 0o777 == 0o700
    assert (runtime / "mcp-ssh/credential.json").stat().st_mode & 0o777 == 0o600
    assert main(["auth-headers"]) == 0
    assert json.loads(capsys.readouterr().out) == {"Authorization": "Bearer secret"}
    files.close()
    assert main(["auth-headers"]) == 1
    assert capsys.readouterr().out == ""


def test_only_one_session():
    files = SessionFiles()
    files.publish("secret")
    with pytest.raises(RuntimeStateError, match="already running"):
        SessionFiles()
    assert read_token() == "secret"
    files.close()
    SessionFiles().close()


def test_credential_left_by_a_crash_is_not_served():
    files = SessionFiles()
    files.publish("old")
    os.close(files._lock_fd)  # what the kernel does when a process dies
    with pytest.raises(RuntimeStateError):
        read_token()
    replacement = SessionFiles()
    assert not (replacement.dir / "credential.json").exists()
    replacement.close()


def test_insecure_locations_are_refused(runtime, tmp_path, monkeypatch):
    (tmp_path / "elsewhere").mkdir(mode=0o700)
    (runtime / "mcp-ssh").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(RuntimeStateError):
        SessionFiles()
    (runtime / "mcp-ssh").unlink()
    runtime.chmod(0o755)
    with pytest.raises(RuntimeStateError):
        SessionFiles()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "missing"))
    with pytest.raises(RuntimeStateError):
        SessionFiles()


def test_insecure_credential_is_refused():
    files = SessionFiles()
    files.publish("secret")
    (files.dir / "credential.json").chmod(0o644)
    with pytest.raises(RuntimeStateError):
        read_token()
    files.close()


def test_runtime_directory_is_found_without_the_variable(monkeypatch):
    """Codex runs the header helper without XDG_RUNTIME_DIR."""
    default = Path(f"/run/user/{os.getuid()}")
    if not default.is_dir():
        pytest.skip("no systemd-style runtime directory")
    monkeypatch.delenv("XDG_RUNTIME_DIR")
    assert _runtime_dir() == default / "mcp-ssh"
