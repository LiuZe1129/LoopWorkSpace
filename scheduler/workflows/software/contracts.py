"""软件角色、工具与产物约束；由软件工作流注册。"""
from ...role_contracts import ToolContract

NODE_TYPE_ARTIFACT_TYPES = {
    "governance": {"node-result"},
    "plan_gate": {"gate-result"},
    "architecture": {"node-result"},
    "compiler": {"node-result"},
    "implementation": {"node-result"},
    "test": {"test-result"},
    "gate": {"gate-result"},
    "review": {"review-result"},
    "deploy": {"deploy-result"},
    "conformance": {"conformance-report"},
}


DEFAULT_TOOL_CONTRACTS: dict[str, ToolContract] = {
    "gate-auto": ToolContract(
        agent="gate-auto",
        node_types={"governance", "plan_gate", "compiler", "gate", "conformance"},
        allowed_tools=["read_json", "write_json", "shell_check", "artifact_register"],
        read_paths=["specs/**", ".loop/runs/{run_id}/**", ".loop/memory/**"],
        write_paths=[".loop/runs/{run_id}/artifacts/**", ".loop/runs/{run_id}/*.json"],
        artifact_types={"node-result", "gate-result", "conformance-report"},
    ),
    "orchestrator-llm": ToolContract(
        agent="orchestrator-llm",
        node_types={"governance"},
        allowed_tools=["read_json", "write_json", "llm_plan"],
        read_paths=["specs/**", ".loop/runs/{run_id}/**", ".loop/context.md", ".loop/memory/**"],
        write_paths=[".loop/runs/{run_id}/artifacts/**"],
        artifact_types={"node-result"},
    ),
    "architect-agent": ToolContract(
        agent="architect-agent",
        node_types={"architecture"},
        allowed_tools=["read_json", "write_json", "llm_architecture"],
        read_paths=["specs/**", ".loop/runs/{run_id}/**", "shared/**", "doc/**", ".loop/memory/**"],
        write_paths=[".loop/runs/{run_id}/artifacts/**", "shared/**"],
        artifact_types={"node-result"},
    ),
    "backend-dev": ToolContract(
        agent="backend-dev",
        node_types={"implementation"},
        allowed_tools=["read_json", "code_edit", "shell_test", "write_json"],
        read_paths=["specs/**", ".loop/runs/{run_id}/**", "projects/**", "shared/**", ".loop/memory/**"],
        write_paths=["projects/**", "shared/**", ".loop/runs/{run_id}/artifacts/**"],
        artifact_types={"node-result"},
    ),
    "frontend-dev": ToolContract(
        agent="frontend-dev",
        node_types={"implementation"},
        allowed_tools=["read_json", "code_edit", "shell_test", "write_json"],
        read_paths=["specs/**", ".loop/runs/{run_id}/**", "projects/**", "shared/**", ".loop/memory/**"],
        write_paths=["projects/**", "shared/**", ".loop/runs/{run_id}/artifacts/**"],
        artifact_types={"node-result"},
    ),
    "client-dev": ToolContract(
        agent="client-dev",
        node_types={"implementation"},
        allowed_tools=["read_json", "code_edit", "shell_test", "write_json"],
        read_paths=["specs/**", ".loop/runs/{run_id}/**", "projects/**", "shared/**", ".loop/memory/**"],
        write_paths=["projects/**", "shared/**", ".loop/runs/{run_id}/artifacts/**"],
        artifact_types={"node-result"},
    ),
    "test-agent": ToolContract(
        agent="test-agent",
        node_types={"test"},
        allowed_tools=["read_json", "shell_test", "write_json"],
        read_paths=["specs/**", ".loop/runs/{run_id}/**", "projects/**", "shared/**"],
        write_paths=[".loop/runs/{run_id}/artifacts/**"],
        artifact_types={"test-result"},
    ),
    "review-agent": ToolContract(
        agent="review-agent",
        node_types={"review"},
        allowed_tools=["read_json", "llm_review", "write_json"],
        read_paths=["specs/**", ".loop/runs/{run_id}/**", "projects/**", "shared/**", ".loop/memory/**"],
        write_paths=[".loop/runs/{run_id}/artifacts/**"],
        artifact_types={"review-result"},
    ),
    "devops-agent": ToolContract(
        agent="devops-agent",
        node_types={"deploy"},
        allowed_tools=["read_json", "shell_deploy", "write_json"],
        read_paths=["specs/**", ".loop/runs/{run_id}/**", "projects/**", "shared/**"],
        write_paths=[".loop/runs/{run_id}/artifacts/**"],
        artifact_types={"deploy-result"},
    ),
}


