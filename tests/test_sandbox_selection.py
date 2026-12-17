import os
import socket
from pathlib import Path

import pytest

from harness.runtime_factory import RuntimeFactory
from harness.sandbox.base import SandboxExecRequest, SandboxSpec
from harness.sandbox.docker_runtime import DockerSandboxRuntime
from harness.sandbox.windows_runtime import WindowsSandboxRuntime


def test_select_runtime(tmp_path, monkeypatch):
    monkeypatch.setattr("sys.platform", "win32")
    config = tmp_path / "config"
    config.mkdir()
    assert isinstance(RuntimeFactory(tmp_path)._select_sandbox(), WindowsSandboxRuntime)
    path = config / "sandbox.json"
    path.write_text('{"mode":"docker-fallback"}')
    for available, expected in [(False, WindowsSandboxRuntime), (True, DockerSandboxRuntime)]:
        monkeypatch.setattr(DockerSandboxRuntime, "is_available", lambda self: available)
        assert isinstance(RuntimeFactory(tmp_path)._select_sandbox(), expected)
    path.write_text('{"mode":"docker"}')
    assert isinstance(RuntimeFactory(tmp_path)._select_sandbox(), DockerSandboxRuntime)
    path.write_text('{"mode":"unknown"}')
    with pytest.raises(ValueError):
        RuntimeFactory(tmp_path)._select_sandbox()


@pytest.mark.parametrize("mode", ["system", "docker", "docker-fallback"])
def test_mac_uses_docker(tmp_path, monkeypatch, mode):
    monkeypatch.setattr("sys.platform", "darwin")
    config = tmp_path / "config"
    config.mkdir()
    (config / "sandbox.json").write_text('{"mode":"' + mode + '"}')
    monkeypatch.setattr(DockerSandboxRuntime, "is_available", lambda self: False)
    assert isinstance(RuntimeFactory(tmp_path)._select_sandbox(), DockerSandboxRuntime)


@pytest.mark.skipif(os.environ.get("LOOP_WINDOWS_SMOKE") != "1", reason="requires Windows user profile")
def test_windows_tool_execution(tmp_path):
    root = Path(__file__).resolve().parents[1]
    from scripts.prepare_windows_sandbox_tools import prepare
    prepare(tmp_path / "tools")
    runtime = WindowsSandboxRuntime(tmp_path, root / "bin/loop-appcontainer.exe", tmp_path / "tools")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    handle = runtime.create(SandboxSpec("smoke", "a", workspace))
    try:
        result = runtime.exec(handle, SandboxExecRequest(
            ("python", "-c", "from pathlib import Path; Path('proof').write_bytes(b'ok')"), 10, 4096))
        assert result.exit_code == 0, result.stderr
        assert (workspace / "proof").read_bytes() == b"ok"
        private = tmp_path / "private"
        private.write_bytes(b"host")
        denied = runtime.exec(handle, SandboxExecRequest(
            ("python", "-c", "import sys; open(sys.argv[1], 'rb').read()", str(private)), 10, 4096))
        assert denied.exit_code != 0 and b"PermissionError" in denied.stderr
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            with socket.create_connection(listener.getsockname(), 2):
                accepted, _ = listener.accept()
                accepted.close()
            probe = "import socket,sys; socket.create_connection(('127.0.0.1',int(sys.argv[1])),2)"
            network = runtime.exec(handle, SandboxExecRequest(
                ("python", "-c", probe, str(listener.getsockname()[1])), 5, 4096))
            assert network.exit_code == 1
            assert b"10013" in network.stderr or b"TimeoutError" in network.stderr
        timeout = runtime.exec(handle, SandboxExecRequest(
            ("python", "-c", "import time; time.sleep(10)"), 0.3, 4096))
        assert timeout.timed_out
        assert runtime.inspect(handle).status == "stopped"
    finally:
        runtime.destroy(handle)
