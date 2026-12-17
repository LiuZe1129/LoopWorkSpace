"""macOS 上供受信项目使用的 Harness 本地工作区执行器。"""
import os
import sys
import threading
from pathlib import Path
from uuid import uuid4

from harness.errors import InfrastructureUnavailableError
from .base import SandboxExecResult, SandboxHandle, SandboxInfo
from .docker_runtime import BoundedCommandRunner


class LocalWorkspaceRuntime:
    """在每个 Attempt 的工作目录中启动本机进程，供 Harness 调用本机工具链。"""

    backend = "macos-local"

    def __init__(self, root: Path):
        self.root = root.resolve()
        self.stops = {}
        self.running = set()
        self.lock = threading.Condition()

    def create(self, spec):
        """登记本地 Harness 工作区与取消信号。"""
        workspace = spec.workspace.resolve(strict=True)
        workspace.relative_to(self.root)
        if spec.readonly_inputs:
            raise ValueError("Local workspace does not implement read-only mounts")
        handle = SandboxHandle(spec.sandbox_id, spec.attempt_id, uuid4().hex, workspace)
        with self.lock:
            self.stops[handle.runtime_id] = threading.Event()
        return handle

    def exec(self, handle, request):
        """从 Attempt 目录执行 argv，按 Harness 限额捕获命令结果。"""
        argv = list(request.argv)
        if not argv:
            raise ValueError("Missing command")
        if argv[0] in {"python", "python3"}:
            argv[0] = sys.executable
        env = {key: os.environ[key] for key in ("PATH", "LANG", "HOME", "TMPDIR", "DEVELOPER_DIR", "SDKROOT")
               if key in os.environ}
        env.update(request.environment)
        with self.lock:
            stop = self.stops.get(handle.runtime_id)
            if stop is None or stop.is_set() or handle.runtime_id in self.running:
                raise InfrastructureUnavailableError("Local workspace stopped or busy")
            self.running.add(handle.runtime_id)
        try:
            result = BoundedCommandRunner().run(
                argv, cwd=handle.workspace, env=env, process_group=True, stop=stop,
                timeout_seconds=request.timeout_seconds, max_output_bytes=request.max_output_bytes,
                stdin=request.stdin,
            )
            if result.timed_out or result.output_limit_exceeded:
                stop.set()
            return SandboxExecResult(**vars(result))
        finally:
            with self.lock:
                self.running.discard(handle.runtime_id)
                self.lock.notify_all()

    def inspect(self, handle):
        """返回当前 Harness 进程持有的 Attempt 状态。"""
        with self.lock:
            stop = self.stops.get(handle.runtime_id)
            status = "running" if stop is not None and not stop.is_set() else "stopped"
        return SandboxInfo(handle.sandbox_id, handle.runtime_id, status)

    def cancel(self, handle):
        """停止执行并等待 Harness 命令退出。"""
        with self.lock:
            stop = self.stops.get(handle.runtime_id)
            if stop is not None:
                stop.set()
                self.lock.wait_for(lambda: handle.runtime_id not in self.running)

    def destroy(self, handle):
        """释放本地 Harness Attempt 的登记信息。"""
        self.cancel(handle)
        with self.lock:
            self.stops.pop(handle.runtime_id, None)
