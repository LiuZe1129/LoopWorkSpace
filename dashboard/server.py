"""Local review console and projection of Spec-Graphflow workspace records."""

import argparse
import json
import hashlib
import shutil
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit, quote


ASSETS = Path(__file__).with_name("static")
ROUTES = {"/": ("index.html", "text/html"), "/board.css": ("board.css", "text/css"),
          "/board.js": ("board.js", "text/javascript")}


def objects(values):
    return [v for v in values if isinstance(v, dict)] if isinstance(values, list) else []


def pick(record, *keys):
    return {key: record[key] for key in keys if key in record}


def event_facts(event):
    facts = pick(event, "timestamp", "type", "event_type", "node_id", "attempt_id",
                 "spec_version", "old_version", "new_version", "new_run_id", "superseded_run_id",
                 "template_id", "path", "retry_count", "max_retries", "artifact_count",
                 "wp_count", "overall", "issue_count", "reason", "error")
    if isinstance(event.get("invalidated_nodes"), list):
        facts["invalidated_count"] = len(event["invalidated_nodes"])
    payload = event.get("payload")
    if isinstance(payload, dict):
        # Only structured counters, statuses and tool names belong on the timeline.
        for key in ("from", "to", "attempt_sequence", "tool_name", "status", "checks", "failed_checks"):
            if isinstance(payload.get(key), (str, int)):
                facts[key] = payload[key]
    return facts


class Reader:
    def __init__(self, root):
        self.root = root.resolve()
        self.warnings = []

    def read(self, path, *, events=False):
        empty = [] if events else {}
        # Only fixed store layouts are scanned. Never follow a record's path to a file.
        if not path.resolve().is_relative_to(self.root):
            return empty
        try:
            if events:
                # Poll a bounded tail even when model/tool histories grow large.
                with path.open("rb") as stream:
                    size = stream.seek(0, 2)
                    stream.seek(max(0, size - 262144))
                    if stream.tell():
                        stream.readline(262144)
                    lines = stream.read(262144).splitlines()[-60:]
                recent = []
                for line in lines:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(event, dict):
                        recent.append(event_facts(event))
                return recent
            with path.open(encoding="utf-8-sig") as stream:
                data = json.load(stream)
                if isinstance(data, dict):
                    return data
                raise ValueError("expected object")
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            self.warnings.append(str(path.relative_to(self.root)))
        return empty

    def executions(self):
        base = self.root / ".loop/harness"
        tasks = {}
        for path in base.glob("tasks/*/task.json"):
            task = self.read(path)
            if task.get("task_id"):
                tasks[task["task_id"]] = task
        index = defaultdict(list)
        for path in sorted(base.glob("executions/*/execution.json")):
            execution = self.read(path)
            task = tasks.get(execution.get("task_id"))
            if not task:
                continue
            folder = path.parent
            result = self.read(folder / "result.json")
            view = pick(execution, "execution_id", "task_id", "status", "created_at",
                        "attempt_ids", "active_attempt_id", "last_error")
            view["agent"] = (task.get("agent_profile") or {}).get("agent_id")
            view["result"] = pick(result, "summary", "status", "error_message", "failure_kind")
            validation = result.get("validation") or {}
            view["checks"] = [pick(c, "check_id", "passed", "message")
                              for c in objects(validation.get("checks"))]
            view["evidence"] = [pick(e, "type", "path") for e in objects(result.get("evidence"))]
            view["events"] = self.read(folder / "events.jsonl", events=True)
            index[task.get("graph_run_id"), task.get("node_id")].append(view)
        for history in index.values():
            history.sort(key=lambda e: e.get("created_at", ""), reverse=True)
        return index

    def run(self, folder, state, spec, executions):
        run_id = state["run_id"]
        if (folder / "active-revision.json").is_file():
            from scheduler.workflow import RevisionStore
            bundle = RevisionStore(self.root, run_id).current()
            if bundle["binding"]["definition"].get("completion_ref") or not state.get("bound_spec"):
                from dashboard.workflows import project
                return project(self, folder, state, executions)
        graph = self.read(folder / "execution-graph.json")
        plan = self.read(folder / "execution-plan.json")
        report = self.read(folder / "conformance-report.json")
        artifacts = {}
        for path in (folder / "artifacts").glob("*.json"):
            data = self.read(path)
            if data.get("node_id") == path.stem:
                artifacts[path.stem] = pick(data, "status", "summary", "agent", "error",
                                            "validation_status", "verdict", "failure_kind", "execution_id")
                if data.get("checks"):
                    artifacts[path.stem]["checks"] = [pick(c, "id", "passed", "exit_code", "expect")
                                                      for c in objects(data["checks"])]
        statuses = {}
        for field, status in [("current_nodes", "current"), ("completed_nodes", "done"),
                              ("blocked_nodes", "blocked"), ("failed_nodes", "failed")]:
            statuses.update(dict.fromkeys(state.get(field) or [], status))
        nodes = {}
        for item in objects(graph.get("nodes")):
            if item.get("id"):
                nodes[item["id"]] = pick(item, "id", "label", "agent", "work_package_id", "type")
        for node in set(statuses) | {n for r, n in executions if r == run_id and n}:
            nodes.setdefault(node, {"id": node})
        for node, view in nodes.items():
            view.update(lifecycle=(state.get("node_states") or {}).get(node),
                        attempt=(state.get("attempts") or {}).get(node, 0),
                        status=statuses.get(node, "pending"), artifact=artifacts.get(node),
                        executions=executions.get((run_id, node), []))
        packages = [pick(p, "id", "title", "implementation_focus", "acceptance_criteria")
                    for p in objects(plan.get("work_packages"))]
        return dict(id=run_id, version=state["bound_spec"].get("version"), title=(spec.get("intent") or {}).get("summary"),
                    downloadable=(state.get("status") == "DONE" and (folder / "artifacts/delivery.zip").is_file()),
                    status=state.get("status"), error=state.get("last_error"), nodes=list(nodes.values()),
                    packages=packages, acceptance=criteria(spec, report),
                    evaluated=bool(report), events=self.read(folder / "events.jsonl", events=True))

    def board(self):
        groups = {}
        snapshots = {}
        executions = self.executions()

        def group(project, spec_id):
            return groups.setdefault((project, spec_id), dict(project=project, id=spec_id,
                                     title=spec_id, versions=[], runs=[]))

        for pattern in ("*/drafts/*.json", "*/published/*/*/spec-snapshot.json"):
            for path in sorted((self.root / "specs").glob(pattern)):
                spec = self.read(path)
                if not spec.get("spec_id"):
                    continue
                task = group(spec.get("project") or "—", spec["spec_id"])
                snapshots[path.relative_to(self.root).as_posix()] = (task, spec)
                title = (spec.get("intent") or {}).get("summary") or spec["spec_id"]
                task["versions"].append(dict(version=spec.get("version"), title=title,
                                             acceptance=criteria(spec, {})))
        for path in sorted((self.root / ".loop/runs").glob("*/run-state.json")):
            state = self.read(path)
            binding = state.get("bound_spec") or {}
            if not state.get("run_id"):
                continue
            if not binding:
                if (path.parent / "active-revision.json").is_file():
                    try:
                        from dashboard.workflows import project
                        run = project(self, path.parent, state, executions)
                        task = group(run["workflow"]["workflow_id"], state["run_id"])
                        task["runs"].append(run)
                        task["title"] = run["title"]
                    except (ValueError, OSError, KeyError) as exc:
                        self.warnings.append(str(exc))
                continue
            matched = snapshots.get(str(binding.get("snapshot_uri", "")).replace(chr(92), "/"))
            task, spec = matched if matched else (group("未定位项目", binding.get("spec_id", "—")), {})
            task["runs"].append(self.run(path.parent, state, spec, executions))
        for task in groups.values():
            task["versions"].sort(key=lambda v: v["version"] or 0, reverse=True)
            if task["versions"]:
                task["title"] = task["versions"][0]["title"]
            task["runs"].sort(key=lambda r: (r["status"] != "SUPERSEDED", r["version"] or 0,
                                              r["events"][-1].get("timestamp", "") if r["events"] else ""),
                              reverse=True)
        return {"tasks": sorted(groups.values(), key=lambda t: (not t["runs"], t["project"], t["id"])),
                "warnings": self.warnings}


def criteria(spec, report):
    results = defaultdict(list)
    for item in objects(report.get("acceptance_criteria")):
        results[item.get("acceptance_id")].append(pick(item, "status", "verification_node", "evidence_refs"))
    rows = {}
    for item in objects(spec.get("acceptance_criteria")):
        key = item.get("id")
        if key:
            checks = results[key]
            statuses = {check.get("status") for check in checks}
            status = "UNVERIFIED" if report else "PENDING"
            if "FAIL" in statuses:
                status = "FAIL"
            elif statuses == {"PASS"}:
                status = "PASS"
            rows[key] = dict(id=key, title=item.get("summary") or key,
                             status=status, checks=checks,
                             node=checks[0].get("verification_node") if len(checks) == 1 else None,
                             evidence=list(dict.fromkeys(ref for c in checks for ref in c.get("evidence_refs", []))))
            generation = str(item.get("generation_status", "")).lower()
            if generation in {"failed", "pending"}:
                rows[key]["generation_status"] = generation
    return list(rows.values())


def review_run(root, data):
    from scheduler.lifecycle import LifecycleEngine
    from scheduler.path_security import validate_path_segment
    from scheduler.workflow import RevisionStore, load_workflow_executor
    from scheduler.workflow_loaders import builtin

    run_id = validate_path_segment(data.get("run_id", ""))
    wait_id, action, note = (data.get(k) for k in ("wait_id", "action", "note"))
    if action not in ("approve", "reject") or not isinstance(note, str) or len(note) > 2000:
        raise ValueError("无效的审核决定或备注")
    binding = RevisionStore(root, run_id).current()["binding"]
    if binding.get("runtime_engine") != "lifecycle.v1":
        raise ValueError("该运行未启用交互审核")
    executor = load_workflow_executor(root, run_id, builtin(root, binding))
    wait = executor.store.read_state(run_id).runtime.get("wait") or {}
    if wait.get("condition") != "approval" or wait.get("id") != wait_id:
        raise ValueError("审核已变化，请刷新运行记录")
    state = LifecycleEngine(executor).resolve_wait(run_id, wait_id, action=action,
                                                  evidence={"note": note.strip()})
    if action == "approve":
        return {"status": executor.run(run_id).status}
    return {"status": state.status}


class Handler(BaseHTTPRequestHandler):
    def download(self, run_id, delivery_id=None):
        if not run_id or Path(run_id).name != run_id or any(c in run_id for c in "/\\:") or run_id in {".", ".."}:
            self.send_error(404)
            return
        root = self.server.workspace
        folder = root / ".loop" / "runs" / run_id
        if (folder / "delivery-receipt.json").is_file():
            try:
                from scheduler.completion import load_delivery, file_hash
                archive, item, _ = load_delivery(root, run_id, delivery_id)
                with archive.open("rb") as stream:
                    sha = hashlib.sha256()
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        sha.update(chunk)
                    if sha.hexdigest() != item["sha256"]:
                        raise ValueError("delivery changed before download")
                    stream.seek(0)
                    self.send_response(200)
                    self.send_header("Content-Type", item["media_type"])
                    self.send_header("Content-Disposition", "attachment; filename*=UTF-8\'\'" + quote(item["filename"]))
                    self.send_header("Content-Length", str(item["size"]))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    shutil.copyfileobj(stream, self.wfile)
            except (ValueError, OSError, KeyError):
                self.send_error(409)
            return
        archive = folder / "artifacts" / "delivery.zip"
        reader = Reader(root)
        state = reader.read(folder / "run-state.json")
        receipt = reader.read(folder / "artifacts" / "deploy_node.json")
        expected = archive.relative_to(root).as_posix()
        if (state.get("status") != "DONE" or state.get("run_id") != run_id or
                receipt.get("archive") != expected or archive.resolve() != archive or not archive.is_file()):
            self.send_error(404)
            return
        with archive.open("rb") as stream:
            sha = hashlib.sha256()
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                sha.update(chunk)
            if sha.hexdigest() != receipt.get("sha256"):
                self.send_error(409)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", 'attachment; filename="delivery.zip"')
            self.send_header("Content-Length", str(stream.tell()))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            stream.seek(0)
            shutil.copyfileobj(stream, self.wfile)

    def do_POST(self):
        if self.path != "/api/review":
            self.send_error(404)
            return
        host = self.headers.get("Host", "")
        port = self.server.server_port
        if (host not in {f"localhost:{port}", f"127.0.0.1:{port}"}
                or self.headers.get("Origin") != f"http://{host}"):
            self.send_error(403)
            return
        if self.headers.get_content_type() != "application/json":
            self.send_error(415)
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 16384:
                raise ValueError("无效的请求长度")
            data = json.loads(self.rfile.read(size))
            if not isinstance(data, dict):
                raise ValueError("无效的审核请求")
            result = review_run(self.server.workspace, data)
            code = 200
        except (ValueError, KeyError, OSError, RuntimeError) as exc:
            result = {"error": str(exc)}
            code = 409
        content = json.dumps(result, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self):
        if self.headers.get("Host", "").split(":")[0].lower() not in {"127.0.0.1", "localhost"}:
            self.send_error(403)
            return
        path = urlsplit(self.path).path
        if path == "/api/delivery":
            self.download(parse_qs(urlsplit(self.path).query).get("run", [""])[0], parse_qs(urlsplit(self.path).query).get("delivery", [None])[0])
            return
        if path == "/api/board":
            content = json.dumps({**Reader(self.server.workspace).board(), "review_enabled": True}, ensure_ascii=False).encode()
            mime = "application/json"
        elif path in ROUTES:
            name, mime = ROUTES[path]
            content = (ASSETS / name).read_bytes()
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; object-src 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(content)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        server.workspace = args.workspace.resolve()
        print(f"http://127.0.0.1:{server.server_port}/", flush=True)
        server.serve_forever()
