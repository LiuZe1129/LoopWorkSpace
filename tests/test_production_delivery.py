"""Software delivery through the public CLI, with offline model and sandbox transports."""
import json
import shutil
import sys
import tempfile

import pytest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from harness.runtime_factory import RuntimeFactory
from scheduler.main import main
from scheduler.runs import GraphRunStore, read_json
from scripts.bootstrap_harness_profiles import bootstrap
from tests.test_harness_stage4 import DecisionProvider, LoopSandboxRuntime
from tests.test_scheduler_runtime import write_change_spec


@pytest.fixture
def project():
    with tempfile.TemporaryDirectory() as directory:
        yield Path(directory)


@pytest.mark.parametrize("rework", [False, True])
def test_publish_executes_delivery_once(project, rework):
    tmp_path = project
    draft = write_change_spec(tmp_path)
    shutil.copytree(Path(__file__).resolve().parents[1] / "agents", tmp_path / "agents")
    bootstrap(tmp_path, model="offline", version="1.0.0")
    complete = {"action": "complete", "result": {"summary": "verified"}}
    provider = DecisionProvider([
        {"action": "tool_call", "tool_name": "write_file",
         "arguments": {"path": "dist/index.html", "content": "demo"}, "idempotency_key": "build"},
        complete, complete, complete,
    ])
    sandbox = LoopSandboxRuntime()
    if rework:
        from harness.sandbox.base import SandboxExecResult
        normal_exec = sandbox.exec
        failed = False
        def fail_first_check(handle, request):
            nonlocal failed
            if request.argv[0] == "printf" and not failed:
                failed = True
                return SandboxExecResult(1, b"", b"test failure", duration_ms=1)
            return normal_exec(handle, request)
        sandbox.exec = fail_first_check
        provider.decisions.extend([complete, complete])
    factory = RuntimeFactory(tmp_path, provider=provider, sandbox_runtime=sandbox)
    argv = ["loop-graphflow", "--root", str(tmp_path), "publish-spec", str(draft)]
    with patch.object(sys, "argv", argv), patch("harness.runtime_factory.RuntimeFactory", return_value=factory):
        code = main()
        directory, = (tmp_path / ".loop/runs").iterdir()
        state = GraphRunStore(tmp_path).read_state(directory.name)
        failures = [e for e in map(json.loads, (directory / "events.jsonl").read_text().splitlines())
                    if e["type"] == "node_failed"]
        assert code == 0, [(e["node_id"], e["error"]) for e in failures]
        assert main() == 0
    assert state.status == "DONE"
    assert set(state.node_states.values()) == {"SUCCEEDED"}
    assert state.attempts["wp-r1_implement"] == (2 if rework else 1)
    assert state.attempts["wp-r1_test"] == (2 if rework else 1)
    assert state.attempts["deploy_node"] == 1
    from scheduler.retry import RetryManager
    assert RetryManager(project).reset_node(state.run_id, "deploy_node").issues
    assert read_json(directory / "evidence-manifest.json")["spec_version"] == 1
    with ZipFile(directory / "artifacts/delivery.zip") as archive:
        assert archive.namelist() == ["index.html"]
        assert archive.read("index.html") == b"demo"
    from dashboard.server import Handler
    from types import SimpleNamespace
    from io import BytesIO
    from unittest.mock import Mock
    response = Mock(server=SimpleNamespace(workspace=tmp_path.resolve()), wfile=BytesIO())
    Handler.download(response, state.run_id)
    response.send_response.assert_called_once_with(200)
    assert response.wfile.getvalue() == (directory / "artifacts/delivery.zip").read_bytes()
    assert len(list((tmp_path / ".loop/runs").iterdir())) == 1
    gate = read_json(directory / "artifacts/final_gate_node.json")
    assert any(c["check_id"] == "a1" and c["passed"] for c in gate["checks"])


def test_missing_acceptance_pauses_before_implementation(project):
    from tests.test_scheduler_runtime import change_spec_payload
    payload = change_spec_payload()
    del payload["acceptance_criteria"][0]["expect"]
    draft = write_change_spec(project, payload)
    shutil.copytree(Path(__file__).resolve().parents[1] / "agents", project / "agents")
    bootstrap(project, model="offline", version="1.0.0")
    with patch.object(sys, "argv", ["sched", "--root", str(project), "publish-spec", str(draft)]):
        assert main() == 2
    directory, = (project / ".loop/runs").iterdir()
    state = GraphRunStore(project).read_state(directory.name)
    assert state.status == "AWAITING_INPUT"
    assert state.runtime["wait"]["reason"] == "spec_change"
    assert state.node_states["planning_node"] == "WAITING_INPUT"
    assert state.runtime["wait"]["condition"] == "validated_input"
    assert state.runtime["wait"]["deadline"] > state.runtime["wait"]["created_at"]
    assert not (directory / "artifacts/delivery.zip").exists()
