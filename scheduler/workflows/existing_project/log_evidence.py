"""人工日志证据的确定性校验；不推断日志来源，也不判定功能验收。"""
from __future__ import annotations

import hashlib
from pathlib import Path

from scheduler.path_security import validate_path_segment


MAX_LOG_BYTES = 10 * 1024 * 1024


def inspect_log(directory: Path, filename: str, *, required_text=()):
    """检查单个 UTF-8 日志并返回摘要；不移动或修改用户文件。"""
    if not isinstance(filename, str):
        raise ValueError("log filename must be a string")
    validate_path_segment(filename, "log filename")
    directory = Path(directory)
    path = directory / filename
    if directory.is_symlink() or path.is_symlink() or not directory.is_dir() or not path.is_file():
        raise ValueError("log directory or regular file is missing or is a symlink")
    if not isinstance(required_text, (list, tuple)) or any(not isinstance(item, str) or not item for item in required_text):
        raise ValueError("required_text must contain nonempty strings")
    with path.open("rb") as stream:
        data = stream.read(MAX_LOG_BYTES + 1)
    if not data or len(data) > MAX_LOG_BYTES:
        raise ValueError("log is empty or exceeds size limit")
    try:
        content = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("log must be UTF-8") from exc
    missing = [item for item in required_text if item not in content]
    if missing:
        raise ValueError("log is missing required text: " + ", ".join(missing))
    return {"filename": filename, "size_bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
            "required_text": list(required_text)}


def verify_log(directory: Path, receipt: dict):
    """复核已检查文件是否仍与摘要一致。"""
    actual = inspect_log(directory, receipt["filename"], required_text=receipt["required_text"])
    if actual != receipt:
        raise ValueError("log differs from inspected evidence")
    return actual
