"""统一工作流发布入口，工作流包负责把业务输入转换为 PublicationSpec。"""
import argparse
import importlib
import json
from dataclasses import asdict
from pathlib import Path

from .publication import PublicationService
from .workflow import load_workflow_executor
from .path_security import resolve_within
from .lifecycle import TERMINAL

def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=".")
    commands = parser.add_subparsers(dest="command", required=True)
    publish = commands.add_parser("publish")
    publish.add_argument("request")
    publish.add_argument("--package", default="scheduler.workflows.report_publication:prepare")
    publish.add_argument("--execute", action="store_true")
    status = commands.add_parser("status")
    status.add_argument("run_id")
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    try:
        if args.command == "status":
            from .runs import GraphRunStore
            from .workflow import RevisionStore
            state = GraphRunStore(root).read_state(args.run_id)
            bundle = RevisionStore(root, args.run_id).current()
            result = {"run_id": args.run_id, "status": state.status, "workflow": bundle["binding"]["workflow"],
                      "error": state.last_error, "wait": state.runtime.get("wait")}
        else:
            module, name = args.package.split(":", 1)
            request = json.loads(resolve_within(root, args.request).read_text(encoding="utf-8"))
            spec = getattr(importlib.import_module(module), name)(root, request)
            expected = request.get("workflow")
            if not isinstance(expected, dict) or not expected or any(asdict(spec.reference).get(k) != v for k, v in expected.items()) or not {"workflow_id", "version"} <= set(expected):
                raise ValueError("request must select the exact workflow id/version")
            result = PublicationService(root).publish(spec)
            if args.execute:
                executor = load_workflow_executor(root, result["run_id"], spec.registry)
                for _ in range(64):
                    result["status"] = executor.run(result["run_id"]).status
                    state = executor.store.read_state(result["run_id"])
                    if result["status"] in TERMINAL or result["status"] == "INVALID_EVIDENCE" or result["status"].startswith("AWAITING_") or state.runtime.get("retry_due"):
                        break
        print(json.dumps(result, ensure_ascii=False))
        status = result["status"]
        return 0 if status in {"DONE", "ACCEPTED"} else 1 if status == "INVALID_EVIDENCE" or status in TERMINAL else 2
    except (OSError, ValueError, KeyError) as exc:
        print(json.dumps({"error": type(exc).__name__, "message": str(exc)}, ensure_ascii=False))
        return 1

if __name__ == "__main__":
    raise SystemExit(main())
