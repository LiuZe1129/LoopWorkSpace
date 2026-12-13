"""节点执行公共协议；业务角色与处理器实现均由外部注册。"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Mapping


def freeze(value):
    if isinstance(value, dict):
        return MappingProxyType({k: freeze(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(freeze(v) for v in value)
    return value


def thaw(value):
    if isinstance(value, Mapping):
        return {k: thaw(v) for k, v in value.items()}
    if isinstance(value, tuple):
        return [thaw(v) for v in value]
    return value


@dataclass(frozen=True)
class HandlerRef:
    id: str
    version: str = "1.0.0"
    contract_version: str = "1.0"

    def __post_init__(self):
        if not all(isinstance(v, str) and v for v in (self.id, self.version, self.contract_version)):
            raise ValueError("invalid handler reference")

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, value):
        return cls(**value)


@dataclass(frozen=True)
class NodeError:
    code: str
    category: str
    retryable: bool = False
    details: list[dict] = field(default_factory=list)


@dataclass(frozen=True)
class NodeResult:
    status: str
    summary: str
    artifacts: list[dict[str, str]] = field(default_factory=list)
    error: str | None = None
    error_info: NodeError | None = None
    suggested_action: str | None = None
    wait_reason: str | None = None

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, value):
        payload = dict(value)
        if payload.get("error_info"):
            payload["error_info"] = NodeError(**payload["error_info"])
        return cls(**payload)

    def validate(self):
        allowed = {"success", "failed", "wait_input", "spec_change", "l3_review"}
        if self.status not in allowed:
            raise ValueError(f"unsupported node result status: {self.status}")
        actions = {None, "success", "retry", "rework", "wait_input", "fail"}
        if self.suggested_action not in actions:
            raise ValueError("unsupported suggested action")
        if self.status == "success" and self.suggested_action not in {None, "success"}:
            raise ValueError("success result has inconsistent suggested action")
        if self.status == "failed" and self.suggested_action not in {None, "retry", "rework", "fail"}:
            raise ValueError("failure result has inconsistent suggested action")
        if self.status in {"wait_input", "spec_change", "l3_review"} and self.suggested_action not in {None, "wait_input"}:
            raise ValueError("waiting result has inconsistent suggested action")
        if self.status == "wait_input" and self.wait_reason not in {"human", "spec_change", "reconciliation", "materials"}:
            raise ValueError("wait_input requires a supported wait reason")
        if self.error_info and (type(self.error_info.retryable) is not bool or not self.error_info.code):
            raise ValueError("invalid structured node error")


@dataclass(frozen=True)
class NodeContext:
    root: Path
    run_id: str
    generation: int
    graph_revision: str
    node_id: str
    attempt_id: str
    attempt_number: int
    handler: HandlerRef
    node: Mapping[str, Any]
    graph: Mapping[str, Any]
    run_snapshot: Mapping[str, Any]
    artifact_dir: Path
    input_refs: tuple[str, ...] = ()
    binding_snapshot_ref: str | None = None
    execution_config: Mapping[str, Any] = field(default_factory=dict)

    def legacy_args(self):
        # Compatibility implementations get independent snapshots, never live RunState.
        from .runs import RunState
        from .specs import SpecRef
        payload = thaw(self.run_snapshot)
        payload["bound_spec"] = None if payload["bound_spec"] is None else SpecRef(**payload["bound_spec"])
        node = thaw(self.node)
        if self.execution_config:
            node["execution_config"] = thaw(self.execution_config)
        return self.run_id, thaw(self.graph), RunState(**payload), node


@dataclass(frozen=True)
class HandlerRegistration:
    ref: HandlerRef
    execute: Callable[[NodeContext], NodeResult]
    required_tools: tuple[str, ...] = ()
    required_artifacts: tuple[str, ...] = ()
    max_tasks: int = 0
    refresh_graph: bool = False
    preflight: Callable | None = None
    recover: Callable | None = None

    def __post_init__(self):
        if self.ref.contract_version != "1.0":
            raise ValueError("unsupported handler contract")
        if self.max_tasks not in {0, 1}:
            raise ValueError("stage two allows at most one Task per node attempt")


class HandlerRegistry:
    def __init__(self):
        self._entries = {}

    def register(self, registration: HandlerRegistration):
        ref = registration.ref
        key = (ref.id, ref.version, ref.contract_version)
        if key in self._entries:
            raise ValueError(f"handler already registered: {key}")
        self._entries[key] = registration

    def resolve(self, reference: HandlerRef):
        key = (reference.id, reference.version, reference.contract_version)
        if key not in self._entries:
            raise ValueError(f"handler not registered: {key}")
        return self._entries[key]


class LegacyHandlerAdapter:
    def __init__(self, handler):
        self.handler = handler

    def __call__(self, context):
        return self.handler(*context.legacy_args())
