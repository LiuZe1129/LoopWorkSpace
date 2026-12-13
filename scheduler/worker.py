"""持久化运行扫描器；运行锁由执行器提供，定时重试和恢复共用同一推进函数。"""
from pathlib import Path
import argparse
import importlib
import json
import threading
from .runs import GraphRunStore
from .workflow import RevisionStore, load_workflow_executor
from .lifecycle import TERMINAL, RuntimeStore

class WorkflowWorker:
    def __init__(self, root, registry_loader):
        self.root = Path(root).resolve()
        self.registry_loader = registry_loader

    def tick(self, max_steps=None):
        from .publication import PublicationService
        results = PublicationService(self.root).recover()
        store = GraphRunStore(self.root)
        for directory in sorted(store.runs_dir.iterdir()) if store.runs_dir.exists() else []:
            if not directory.is_dir() or not (directory / "active-revision.json").is_file():
                continue
            try:
                with store.dispatch_lock(directory.name):
                    bundle = RevisionStore(self.root, directory.name).current()
                    if bundle["binding"].get("runtime_engine") != "lifecycle.v1":
                        continue
                    state = RuntimeStore(self.root, directory.name).recover()
                    if state.status in TERMINAL:
                        continue
                    registry = self.registry_loader(bundle["binding"])
                    executor = load_workflow_executor(self.root, directory.name, registry)
                    results[directory.name] = executor.run(directory.name, max_steps)
            except Exception as exc:
                # A missing version is a visible worker error; the binding is never changed.
                results[directory.name] = {"error": type(exc).__name__, "message": str(exc)}
        return results


    def serve(self, stop, interval=1):
        if interval <= 0:
            raise ValueError("worker interval must be positive")
        while not stop.is_set():
            results = self.tick()
            errors = {k: v for k, v in results.items() if isinstance(v, dict)}
            if errors:
                print(json.dumps(errors, ensure_ascii=False), flush=True)
            stop.wait(interval)

def main(argv=None):
    parser = argparse.ArgumentParser(description="Advance persisted workflow runs")
    parser.add_argument("--root", default=".")
    parser.add_argument("--loader", default="scheduler.workflow_loaders:builtin")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--interval", type=float, default=1)
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    module, name = args.loader.split(":", 1)
    loader = getattr(importlib.import_module(module), name)
    worker = WorkflowWorker(root, lambda binding: loader(root, binding))
    if args.once:
        results = worker.tick()
        payload = {key: value if isinstance(value, dict) else {
            "status": value.status, "issues": [i.message for i in value.issues]}
            for key, value in results.items()}
        print(json.dumps(payload, ensure_ascii=False))
        if any(isinstance(v, dict) or v.status in {"FAILED", "ESCALATED"} for v in results.values()):
            return 1
        return 2 if any(v.status not in TERMINAL for v in results.values()) else 0
    try:
        worker.serve(threading.Event(), args.interval)
    except KeyboardInterrupt:
        pass
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
