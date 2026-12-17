"""Agent-Harness 生产运行时装配工厂。

该模块位于 GraphFlow/CLI 入口与 Harness 各基础设施实现之间，集中装配 Controller、
Model Gateway、Tool Router、Docker Sandbox、Workspace、Validator 与真实 Node Handler。
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from scheduler.path_security import resolve_within

from .agent_loop import AgentLoop
from .controller import HarnessController
from .contracts import AgentProfileRef
from .integration import AgentProfile, AgentProfileStore
from .models import ModelGateway, ModelProvider, OpenAIResponsesAdapter
from .models.provider_adapter import GlmChatAdapter
from .sandbox import DockerSandboxRuntime, SandboxManager, SandboxRuntime
from .sandbox.windows_runtime import WindowsSandboxRuntime
from .task_runner import HarnessTaskRunner
from .tools import PolicyEngine, ToolRouter, build_mvp_registry
from .tools.ledger import ToolLedger
from .validation import DeterministicValidator
from .workspace import WorkspaceManager


@dataclass(frozen=True)
class RuntimeConfig:
    """描述正式 Harness 装配参数，位于环境变量到运行时组件之间的配置边界。"""

    docker_image: str = "python:3.12-alpine"
    model_endpoint: str = "https://api.openai.com/v1/responses"
    allow_network: bool = False
    require_image_digest: bool = False
    profile_bindings: str = ".loop/harness/agent-bindings.json"

    sandbox_mode: str = "system"
    windows_launcher: str = "bin/loop-appcontainer.exe"
    windows_tools: str = "bin/windows-tools"

    glm_endpoint: str = "https://open.bigmodel.cn/api/paas/v4/chat/completions"

    @classmethod
    def from_environment(cls, root: Path | None = None) -> "RuntimeConfig":
        """从环境读取显式配置，位于 Harness 进程启动时的生产参数加载环节。"""
        path = (root or Path.cwd()) / "config" / "sandbox.json"
        settings = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
        if not isinstance(settings, dict) or set(settings) - {"mode", "windows_launcher", "windows_tools"}:
            raise ValueError(f"Invalid sandbox configuration: {path}")
        return cls(
            sandbox_mode=settings.get("mode", "system"),
            windows_launcher=settings.get("windows_launcher", cls.windows_launcher),
            windows_tools=settings.get("windows_tools", cls.windows_tools),
            docker_image=os.environ.get("HARNESS_DOCKER_IMAGE", cls.docker_image),
            glm_endpoint=os.environ.get("HARNESS_GLM_ENDPOINT", cls.glm_endpoint),
            model_endpoint=os.environ.get("HARNESS_MODEL_ENDPOINT", cls.model_endpoint),
            allow_network=os.environ.get("HARNESS_ALLOW_NETWORK", "false").lower() == "true",
            require_image_digest=os.environ.get("HARNESS_REQUIRE_IMAGE_DIGEST", "false").lower() == "true",
            profile_bindings=os.environ.get("HARNESS_PROFILE_BINDINGS", cls.profile_bindings),
        )


@dataclass(frozen=True)
class HarnessRuntime:
    """保存已装配组件，位于 GraphFlow、CLI 与恢复 Worker 的共享运行时边界。"""

    controller: HarnessController
    runner: HarnessTaskRunner
    profile_resolver: Callable[[str], AgentProfile]
    sandboxes: SandboxManager


class RuntimeFactory:
    """构建单 Task/Agent/Sandbox 生产链路，位于 Harness 应用 Composition Root。"""

    def __init__(
        self,
        root: Path,
        *,
        config: RuntimeConfig | None = None,
        provider: ModelProvider | None = None,
        sandbox_runtime: SandboxRuntime | None = None,
    ) -> None:
        self.root = root.resolve()
        self.config = config or RuntimeConfig.from_environment(self.root)
        self._provider = provider
        self._sandbox_runtime = sandbox_runtime

    def build(self) -> HarnessRuntime:
        """装配真实 Harness，位于 GraphFlow execute 和 CLI task-run 的共同启动环节。"""
        sandbox_runtime = self._sandbox_runtime or self._select_sandbox()
        uses_image = getattr(sandbox_runtime, "backend", "docker") == "docker"
        if uses_image and self.config.require_image_digest and "@sha256:" not in self.config.docker_image:
            raise RuntimeError("HARNESS_DOCKER_IMAGE must use an immutable sha256 digest")
        controller = HarnessController(self.root)
        provider = self._provider or _LazyProvider(self._model_provider)
        sandboxes = SandboxManager(self.root, sandbox_runtime, image=self.config.docker_image)
        router = ToolRouter(
            build_mvp_registry(),
            PolicyEngine(),
            ToolLedger(self.root),
            sandboxes,
            platform_tools=frozenset({"read_file", "write_file", "shell_exec"}),
            event_store=controller.event_store,
        )
        runner = HarnessTaskRunner(
            self.root,
            controller,
            AgentLoop(controller, ModelGateway(provider), router),
            DeterministicValidator(router),
            sandboxes,
            workspace_manager=WorkspaceManager(self.root),
        )
        resolver = self._profile_resolver()
        return HarnessRuntime(
            controller,
            runner,
            resolver,
            sandboxes,
        )

    def _select_sandbox(self) -> SandboxRuntime:
        mode = self.config.sandbox_mode
        if mode == "macos-local":
            if sys.platform != "darwin":
                raise ValueError("macos-local requires macOS")
            from .sandbox.local_runtime import LocalWorkspaceRuntime
            return LocalWorkspaceRuntime(self.root)
        if mode not in ("system", "docker", "docker-fallback"):
            raise ValueError(f"Unknown sandbox mode: {mode!r}")
        if sys.platform == "darwin":
            return DockerSandboxRuntime(self.root, allow_network=self.config.allow_network)
        if mode != "system":
            docker = DockerSandboxRuntime(self.root, allow_network=self.config.allow_network)
            if mode == "docker" or docker.is_available():
                return docker
        tools = self.root / self.config.windows_tools
        return WindowsSandboxRuntime(self.root, self.root / self.config.windows_launcher, tools)

    def _model_provider(self, family: str) -> ModelProvider:
        """创建正式模型出口，位于 RuntimeFactory 的凭据 fail-closed 边界。"""
        api_key = os.environ.get("CLM_API_KEY", "")
        if family == "glm":
            api_key = os.environ.get("GLM_API_KEY") or api_key
            if not api_key:
                api_key = self._glm_file_key()
            return GlmChatAdapter(api_key, endpoint=self.config.glm_endpoint)
        if not api_key:
            raise RuntimeError("CLM_API_KEY is required for production Harness")
        return OpenAIResponsesAdapter(api_key, endpoint=self.config.model_endpoint)

    def _glm_file_key(self) -> str:
        """读取用户目录中的智谱凭据，供 Harness 首次创建 GLM 适配器时使用。"""
        path = Path.home() / ".config" / "loop-workspace" / "credentials.json"
        try:
            credentials = json.loads(path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            raise RuntimeError(f"Set GLM_API_KEY or CLM_API_KEY, or configure {path}") from None
        except (OSError, UnicodeError, json.JSONDecodeError):
            raise RuntimeError(f"Cannot read credentials JSON: {path}") from None
        key = credentials.get("GLM_API_KEY") if isinstance(credentials, dict) else None
        if not isinstance(key, str) or not key.strip():
            raise RuntimeError(f"Expected a non-empty GLM_API_KEY string in {path}")
        return key.strip()

    def _profile_resolver(self) -> Callable[[str], AgentProfile]:
        """加载 GraphFlow Agent 名称绑定，位于节点身份到不可变 Profile 的解析环节。"""
        path = resolve_within(self.root, *self.config.profile_bindings.replace("\\", "/").split("/"))
        store = AgentProfileStore(self.root)

        def resolve(agent_name: str) -> AgentProfile:
            if not path.is_file():
                raise RuntimeError(f"Harness agent binding file is missing: {self.config.profile_bindings}")
            payload = json.loads(path.read_text(encoding="utf-8"))
            binding = payload.get(agent_name)
            if not isinstance(binding, dict):
                raise RuntimeError(f"Harness agent binding is missing: {agent_name}")
            return store.load(AgentProfileRef.from_dict(binding))

        return resolve



class _LazyProvider:
    """Only model-driven execution needs provider credentials."""

    def __init__(self, factory):
        self.factory = factory
        self.providers = {}

    def complete(self, request, *, timeout_seconds):
        """首次模型调用时加载凭据，位于 Harness 模型策略的延迟装配边界。"""
        family = "glm" if request.model.lower().startswith("glm-") else "openai"
        if family not in self.providers:
            self.providers[family] = self.factory(family)
        return self.providers[family].complete(request, timeout_seconds=timeout_seconds)
