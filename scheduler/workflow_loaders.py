"""根据包注册项恢复固定版本，业务装配由工作流包提供。"""
import importlib
from .workflows import RESTORE_PACKAGES

def builtin(root, binding):
    try:
        target = RESTORE_PACKAGES[binding["workflow"]["workflow_id"]]
    except KeyError as exc:
        raise ValueError("workflow requires an explicit versioned package loader") from exc
    module, name = target.split(":", 1)
    registry = getattr(importlib.import_module(module), name)(root, binding)
    references = {**binding["definition"].get("policy_refs", {}), **binding["assembly"]["config_refs"]}
    for key, ref in references.items():
        actual = registry.register_config(ref["id"], ref["version"], binding["configs"][key])
        if actual != ref:
            raise ValueError("bound configuration hash mismatch")
    return registry
