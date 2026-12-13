"""通用角色的能力、路径和产物契约；由工作流注册。"""
from dataclasses import dataclass
from typing import Any

@dataclass(frozen=True)
class ToolContract:
    agent: str
    node_types: set[str]
    allowed_tools: list[str]
    read_paths: list[str]
    write_paths: list[str]
    artifact_types: set[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "agent": self.agent,
            "node_types": sorted(self.node_types),
            "allowed_tools": self.allowed_tools,
            "read_paths": self.read_paths,
            "write_paths": self.write_paths,
            "artifact_types": sorted(self.artifact_types),
        }


