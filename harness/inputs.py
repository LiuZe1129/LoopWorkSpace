"""校验并快照显式本地物料，位于 Harness 任务输入到沙箱的通用边界。"""
from __future__ import annotations
import hashlib
from pathlib import Path
from scheduler.path_security import resolve_within
from .persistence.atomic import _atomic_write_json


def load_materials(root, task, *, max_bytes=16 * 1024 * 1024):
    """在 Harness 创建 Execution 前核验物料路径、总大小与内容哈希。"""
    loaded = []
    total = 0
    for item in task.input_materials:
        path = Path(item.path)
        if path.is_absolute() or "\\" in item.path or ":" in item.path:
            raise ValueError("input path must be repository-relative")
        source = resolve_within(root, *item.path.split("/"))
        if not source.is_file():
            raise ValueError(f"input material is missing: {item.name}")
        if source.stat().st_size + total > max_bytes:
            raise ValueError("input materials exceed size limit")
        data = source.read_bytes()
        total += len(data)
        if total > max_bytes:
            raise ValueError("input materials exceed size limit")
        digest = hashlib.sha256(data).hexdigest()
        if item.sha256 and item.sha256.removeprefix("sha256:") != digest:
            raise ValueError(f"input hash mismatch: {item.name}")
        loaded.append((item, data, digest))
    return loaded


def stage_materials(root, workspace, execution_id, loaded):
    """将物料复制到隔离工作区，位于 Harness 沙箱启动前的快照环节。"""
    records = []
    for item, data, digest in loaded:
        target = resolve_within(workspace, ".harness-inputs", item.name)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        snapshot = resolve_within(root, ".loop", "harness", "executions", execution_id, "inputs", item.name)
        snapshot.parent.mkdir(parents=True, exist_ok=True)
        snapshot.write_bytes(data)
        records.append({"name": item.name, "source": item.path,
                        "path": f".harness-inputs/{item.name}", "snapshot_ref": snapshot.relative_to(root).as_posix(), "sha256": digest, "size": len(data)})
    manifest = resolve_within(root, ".loop", "harness", "executions", execution_id, "inputs.json")
    _atomic_write_json(manifest, {"inputs": records})
    return records
