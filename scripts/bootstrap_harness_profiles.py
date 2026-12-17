"""Register the versioned profiles for GraphFlow's Harness nodes."""

from __future__ import annotations

import argparse
from pathlib import Path

from harness.errors import AlreadyExistsError
from harness.integration import AgentProfileStore, build_agent_profile
from harness.persistence.atomic import _atomic_write_json, _exclusive_lock, _read_json


ROLE_TOOLS = {
    "gate-auto": ("read_file", "shell_exec"),
    "test-agent": ("read_file", "write_file", "shell_exec"),
    "client-dev": ("read_file", "write_file", "shell_exec"),
    "frontend-dev": ("read_file", "write_file", "shell_exec"),
    "backend-dev": ("read_file", "write_file", "shell_exec"),
}

HARNESS_PROTOCOL = """# Harness 运行协议

每轮只输出一个 JSON 对象，不加 Markdown 围栏。调用工具时输出
{"action":"tool_call","tool_name":"工具名","arguments":{},"idempotency_key":"操作标识"}。
同一次操作重放时沿用标识，参数或操作变化时使用新标识。结束时输出
{"action":"complete","result":{"summary":"工作结果与未验证项"}}。

read_file 接收 path，write_file 接收 path 和 content，shell_exec 接收 argv 数组。
只使用 Task 声明且当前 Profile 提供的工具。使用 read_file 读取必要的 input_refs，
只在任务沙箱内操作。验收由 Harness 执行，如实报告已执行的操作和观察结果。
角色说明中的旧工具名、消息格式和产物交接流程以本协议和当前 Task 契约为准。
遇到 secret:// 引用时保留引用，交由授权验收人处理。
"""


CLIENT_ROLE = """# ClientDevAgent

实现 Task 中声明的 Qt 桌面客户端需求。以 Task 和已发布规格为准选择 Qt 版本、
构建工具、目标平台和验收方式。先检查现有工程及输入材料，再按需要编写、
构建和验证。报告实际观察到的结果与尚未验证的事项。
"""

TEST_ROLE = """# TestAgent
验证当前 Task 绑定的验收项，不扩展未要求的覆盖率、负向场景或报告。
Harness 会在你提交 complete 后独立执行所有绑定验收规则并记录结果。
读取必要的上下文，确认工程和验收命令具备执行条件后立即提交 complete；
无需预先重复执行 Harness 验收。若发现问题，在 result 中如实说明，交由
Harness 的确定性验证判定。不得声称未执行的检查已经通过。
"""

GATE_ROLE = """# GateAgent
执行当前 Task 的门禁。Harness 会在提交 complete 后独立执行全部绑定验收规则。
只读取必要上下文，确认门禁准备就绪后立即按 Harness 协议提交 complete；
不添加未要求的测试或报告，不声称尚未执行的验收已经通过。
"""


def bootstrap(root: Path, *, model: str, version: str) -> Path:
    """Publish profiles before switching the bindings read by RuntimeFactory."""
    store = AgentProfileStore(root)
    bindings_path = store.agents_dir.parent / "agent-bindings.json"
    with _exclusive_lock(bindings_path):
        bindings = _read_json(bindings_path) if bindings_path.is_file() else {}
        for role, tools in ROLE_TOOLS.items():
            source = Path("agents") / f"{role}.md"
            role_prompt = CLIENT_ROLE if role == "client-dev" else TEST_ROLE if role == "test-agent" else GATE_ROLE if role == "gate-auto" else (root / source).read_text(encoding="utf-8")
            profile = build_agent_profile(
                agent_id=role,
                version=version,
                prompt=f"{HARNESS_PROTOCOL}\n{role_prompt}",
                model=model,
                max_input_tokens=24_000,
                max_output_tokens=4_096,
                tools=tools,
                metadata={"source": "scripts/bootstrap_harness_profiles.py" if role == "client-dev" else source.as_posix()},
            )
            reference = profile.to_ref()
            try:
                store.register(profile)
            except AlreadyExistsError:
                # Reuse a version only if both its saved prompt and hash match.
                store.load(reference)
            bindings[role] = reference.to_dict()
        _atomic_write_json(bindings_path, bindings)
    return bindings_path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument("--model", default="glm-5.3")
    parser.add_argument("--version", default="1.0.0")
    args = parser.parse_args()
    print(bootstrap(args.root, model=args.model, version=args.version))


if __name__ == "__main__":
    main()
