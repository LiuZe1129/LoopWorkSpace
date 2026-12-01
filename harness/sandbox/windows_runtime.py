"""Windows 原生沙箱将 Harness 工具执行绑定到独立身份和受限 Job。"""

import ctypes
import os
import subprocess
import threading
import uuid
from pathlib import Path

from harness.errors import InfrastructureUnavailableError
from .base import SandboxExecResult, SandboxHandle, SandboxInfo
from .docker_runtime import BoundedCommandRunner


class WindowsSandboxRuntime:
    """按 Attempt 管理 Harness 的 Windows 隔离身份。"""
    backend = "windows-appcontainer"

    def __init__(self, root, helper, tools_dir):
        self.root = root.resolve()
        self.helper = helper.resolve()
        self.tools = tools_dir.resolve()
        self.active = {}
        self.lock = threading.Condition()
        self.running = set()

    def create(self, spec):
        """在执行工具前创建身份并授权工作区。"""
        if os.name != "nt" or not self.helper.is_file():
            raise InfrastructureUnavailableError(f"Windows AppContainer launcher required: {self.helper}")
        workspace = spec.workspace.resolve(strict=True)
        workspace.relative_to(self.root)
        if spec.network_enabled or spec.readonly_inputs:
            raise InfrastructureUnavailableError("Windows backend requires offline, workspace-only tasks")
        if not (self.tools / "python.exe").is_file():
            raise InfrastructureUnavailableError(f"Missing python.exe in {self.tools}")
        name = "LoopHarness." + uuid.uuid4().hex
        sid = ctypes.c_void_p()
        userenv = ctypes.windll.userenv
        hr = userenv.CreateAppContainerProfile(name, name, name, None, 0, ctypes.byref(sid))
        if hr:
            raise InfrastructureUnavailableError(f"CreateAppContainerProfile failed: {hr:#x}")
        try:
            value = ctypes.c_wchar_p()
            if not ctypes.windll.advapi32.ConvertSidToStringSidW(sid, ctypes.byref(value)):
                raise ctypes.WinError()
            try:
                sid_text = value.value
            finally:
                ctypes.windll.kernel32.LocalFree(value)
            acl = Path(os.environ["SystemRoot"]) / "System32" / "icacls.exe"
            subprocess.run([acl, workspace, "/grant", f"*{sid_text}:(OI)(CI)M"],
                           check=True, capture_output=True)
            with self.lock:
                self.active[name] = (spec, threading.Event(), sid_text)
            return SandboxHandle(spec.sandbox_id, spec.attempt_id, name, workspace)
        except BaseException:
            userenv.DeleteAppContainerProfile(name)
            raise
        finally:
            ctypes.windll.advapi32.FreeSid(sid)

    def exec(self, handle, request):
        """在受限 Job 中执行工具并收集有界输出。"""
        with self.lock:
            entry = self.active.get(handle.runtime_id)
            if not entry or entry[1].is_set():
                raise InfrastructureUnavailableError("Windows sandbox is stopped")
            spec, stop, sid = entry
        name = request.argv[0]
        if not name or any(c in name for c in '/\\:') or name in {".", ".."}:
            raise ValueError("Expected a tool name")
        program = (self.tools / (name if name.lower().endswith(".exe") else name + ".exe")).resolve()
        if program.parent != self.tools or not program.is_file():
            raise InfrastructureUnavailableError(f"Sandbox tool unavailable: {name}")
        if request.environment:
            raise ValueError("Custom Windows tool environment is unsupported")
        memory = spec.memory_limit.lower()
        multipliers = {"k": 1024, "m": 1024**2, "g": 1024**3}
        size = int(memory[:-1]) * multipliers[memory[-1]] if memory[-1] in multipliers else int(memory)
        rate = max(1, min(10000, int(10000 * spec.cpu_limit / (os.cpu_count() or 1))))
        env = {"SystemRoot": os.environ["SystemRoot"], "LOCALAPPDATA": os.environ["LOCALAPPDATA"], "PATH": str(self.tools),
               "TEMP": str(handle.workspace), "TMP": str(handle.workspace), "PYTHONUTF8": "1"}
        with self.lock:
            if stop.is_set() or handle.runtime_id in self.running:
                raise InfrastructureUnavailableError("Windows sandbox stopped or busy")
            self.running.add(handle.runtime_id)
        try:
            outcome = BoundedCommandRunner().run(
                [str(self.helper), sid, str(size), str(spec.pids_limit), str(rate), str(os.getpid()),
                 str(handle.workspace), str(program), *request.argv[1:]],
                timeout_seconds=request.timeout_seconds, max_output_bytes=request.max_output_bytes,
                stdin=request.stdin, stop=stop, env=env,
            )
            if outcome.timed_out or outcome.output_limit_exceeded:
                stop.set()
        finally:
            with self.lock:
                self.running.discard(handle.runtime_id)
                self.lock.notify_all()
        if outcome.exit_code == 0xE0000001:
            raise InfrastructureUnavailableError("AppContainer launch failed: " + outcome.stderr.decode(errors="replace"))
        return SandboxExecResult(**vars(outcome))

    def inspect(self, handle):
        """查询当前 Harness 进程持有的沙箱状态。"""
        with self.lock:
            entry = self.active.get(handle.runtime_id)
            status = "running" if entry and not entry[1].is_set() else "stopped"
        return SandboxInfo(handle.sandbox_id, handle.runtime_id, status)

    def cancel(self, handle):
        """终止工具执行并等待启动器退出。"""
        with self.lock:
            entry = self.active.get(handle.runtime_id)
            if entry:
                entry[1].set()
                self.lock.wait_for(lambda: handle.runtime_id not in self.running)

    def destroy(self, handle):
        """回收 Harness 沙箱身份。"""
        self.cancel(handle)
        with self.lock:
            if handle.runtime_id in self.active:
                _, _, sid = self.active[handle.runtime_id]
                acl = Path(os.environ["SystemRoot"]) / "System32" / "icacls.exe"
                subprocess.run([acl, handle.workspace, "/remove:g", "*" + sid],
                               check=True, capture_output=True)
                hr = ctypes.windll.userenv.DeleteAppContainerProfile(handle.runtime_id)
                if hr:
                    raise InfrastructureUnavailableError(f"DeleteAppContainerProfile failed: {hr:#x}")
                del self.active[handle.runtime_id]
