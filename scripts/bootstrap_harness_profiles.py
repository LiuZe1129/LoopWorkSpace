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


def bootstrap(root: Path, *, model: str, version: str) -> Path:
    """Publish profiles before switching the bindings read by RuntimeFactory."""
    store = AgentProfileStore(root)
    bindings_path = store.agents_dir.parent / "agent-bindings.json"
    with _exclusive_lock(bindings_path):
        bindings = _read_json(bindings_path) if bindings_path.is_file() else {}
        for role, tools in ROLE_TOOLS.items():
            source = Path("agents") / f"{role}.md"
            role_prompt = (root / source).read_text(encoding="utf-8")
            profile = build_agent_profile(
                agent_id=role,
                version=version,
                prompt=f"{HARNESS_PROTOCOL}\n{role_prompt}",
                model=model,
                max_input_tokens=24_000,
                max_output_tokens=4_096,
                tools=tools,
                metadata={"source": source.as_posix()},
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
    parser.add_argument("--model", default="gpt-6.1-terra")
    parser.add_argument("--version", default="1.0.0")
    args = parser.parse_args()
    print(bootstrap(args.root, model=args.model, version=args.version))


if __name__ == "__main__":
    main()
