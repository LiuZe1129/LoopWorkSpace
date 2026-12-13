"""阶段三本地报告工作流入口；发布、服务化推进仍由后续阶段扩展。"""
import argparse
import json
from pathlib import Path

from .workflow import RevisionStore, create_workflow_run, load_workflow_executor
from .workflows.report import register_report_workflow, report_assembly
from .path_security import resolve_within


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=".")
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("report-create")
    create.add_argument("run_id")
    create.add_argument("sources", nargs="+")
    resume = sub.add_parser("report-run")
    resume.add_argument("run_id")
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    registry, reference, roles = register_report_workflow()
    if args.command == "report-create":
        materials = []
        for name in args.sources:
            path = resolve_within(root, name)
            materials.append(f"Source: {name}\n" + path.read_text(encoding="utf-8"))
        assembly = report_assembly(registry, materials)
        executor = create_workflow_run(root, args.run_id, registry, reference, {}, assembly, roles=roles)
    else:
        bundle = RevisionStore(root, args.run_id).current()
        if bundle is None:
            raise ValueError("run has no workflow binding snapshot")
        for key, ref in bundle["binding"]["assembly"]["config_refs"].items():
            actual = registry.register_config(ref["id"], ref["version"], bundle["binding"]["configs"][key])
            if actual != ref:
                raise ValueError("saved configuration hash mismatch")
        executor = load_workflow_executor(root, args.run_id, registry)
    result = executor.run(args.run_id)
    print(json.dumps({"run_id": args.run_id, "status": result.status,
                      "issues": [i.message for i in result.issues]}, ensure_ascii=False))
    return 0 if result.status == "DONE" else 2 if result.status.startswith("AWAITING_") else 1


if __name__ == "__main__":
    raise SystemExit(main())
