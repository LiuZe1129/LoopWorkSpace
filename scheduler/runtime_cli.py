"""通用等待解除和运行控制入口，所有操作按固定绑定加载。"""
import argparse
import importlib
import json
from pathlib import Path
from .workflow import RevisionStore, load_workflow_executor
from .lifecycle import LifecycleEngine, RuntimeStore
from .path_security import resolve_within

def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=".")
    parser.add_argument("--loader", default="scheduler.workflow_loaders:builtin")
    commands = parser.add_subparsers(dest="command", required=True)
    wait = commands.add_parser("resolve-wait")
    wait.add_argument("run_id")
    wait.add_argument("wait_id")
    wait.add_argument("--action", required=True, choices=["approve", "reject", "provide"])
    wait.add_argument("--evidence")
    reopen = commands.add_parser("reopen")
    reopen.add_argument("run_id")
    reopen.add_argument("target")
    for name in ("cancel", "supersede"):
        commands.add_parser(name).add_argument("run_id")
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    module, name = args.loader.split(":", 1)
    loader = getattr(importlib.import_module(module), name)
    try:
        binding = RevisionStore(root, args.run_id).current()["binding"]
        if binding.get("runtime_engine") != "lifecycle.v1":
            raise ValueError("legacy run requires explicit migration")
        executor = load_workflow_executor(root, args.run_id, loader(root, binding))
        engine = LifecycleEngine(executor)
        if args.command == "resolve-wait":
            evidence = None
            if args.evidence:
                evidence = json.loads(resolve_within(root, args.evidence).read_text(encoding="utf-8"))
            state = engine.resolve_wait(args.run_id, args.wait_id, action=args.action, evidence=evidence)
        else:
            state = engine.control(args.run_id, args.command, getattr(args, "target", None))
        print(json.dumps({"run_id": args.run_id, "status": state.status, "generation": state.generation}, ensure_ascii=False))
        return 0
    except (KeyError, ValueError, OSError) as exc:
        print(json.dumps({"error": type(exc).__name__, "message": str(exc)}, ensure_ascii=False))
        return 1

if __name__ == "__main__":
    raise SystemExit(main())
