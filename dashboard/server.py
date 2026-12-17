"""Local review console and projection of Spec-Graphflow workspace records."""

import argparse
import json
import hashlib
import shutil
import os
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
        for key in ("from", "to", "attempt_sequence", "tool_name", "status", "checks", "failed_checks", "error_code"):
            if isinstance(payload.get(key), (str, int)):
                facts[key] = payload[key]
        if event.get("event_type") == "model.call":
            facts.update(pick(payload, "model", "duration_ms", "attempt", "request_id", "error_code", "finish_reason", "output_limit"))
            usage = payload.get("usage")
            if isinstance(usage, dict):
                facts["usage"] = {key: usage[key] for key in ("input_tokens", "output_tokens", "total_tokens", "cost")
                                  if isinstance(usage.get(key), (int, float)) and not isinstance(usage[key], bool)}
            summary = payload.get("response_summary")
            if isinstance(summary, dict):
                safe = pick(summary, "kind", "chars", "line", "column", "position", "shape_truncated")
                shape = summary.get("shape")
                if isinstance(shape, str) and len(shape) <= 180 and set(shape) <= set('{}[],:"\\\n\r\t ·'):
                    safe["shape"] = shape
                if summary.get("parse_error") in {"Expecting value", "Expecting property name enclosed in double quotes", "Expecting ',' delimiter", "Expecting ':' delimiter", "Unterminated string starting at", "Extra data", "Invalid control character at"}:
                    safe["parse_error"] = summary["parse_error"]
                facts["response_summary"] = safe
        if event.get("event_type") == "checkpoint.committed":
            facts.update(pick(payload, "checkpoint_id", "stage"))
        if event.get("event_type") == "tool.path_resolved":
            facts.update(pick(payload, "original_path", "resolved_path"))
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
            attempts = [self.read(p) for p in folder.joinpath("attempts").glob("*.json")]
            latest = max(attempts, key=lambda a: a.get("sequence", 0), default={})
            view["usage"] = latest.get("usage") or result.get("usage") or {}
            view["budget"] = task.get("budget") or {}
            view["result"] = pick(result, "summary", "status", "error_message", "failure_kind")
            if isinstance(result.get("error"), dict):
                view["result"]["error_code"] = result["error"].get("code")
                view["result"]["error_message"] = result["error"].get("message")
            validation = result.get("validation") or {}
            view["checks"] = [pick(c, "check_id", "passed", "message", "evidence")
                              for c in objects(validation.get("checks"))]
            view["evidence"] = [pick(e, "type", "path") for e in objects(result.get("evidence"))]
            view["events"] = self.read(folder / "events.jsonl", events=True)
            source = task.get("source") if isinstance(task.get("source"), dict) else {}
            index[task.get("graph_run_id") or source.get("graph_run_id"),
                  task.get("node_id") or source.get("node_id")].append(view)
        for history in index.values():
            history.sort(key=lambda e: e.get("created_at", ""), reverse=True)
        return index

    def node_detail(self, run_id, node_id, execution_id=None):
        """读取节点已持久化的输入、回执和 Harness 对话记录。"""
        from scheduler.path_security import safe_child, validate_path_segment, resolve_within
        from harness.observability.redaction import redact_value

        validate_path_segment(run_id, "run_id")
        validate_path_segment(node_id, "node_id")
        folder = safe_child(self.root / ".loop" / "runs", run_id, "run_id")
        graph = self.read(folder / "execution-graph.json")
        node = next((n for n in objects(graph.get("nodes")) if n.get("id") == node_id), None)
        if not node:
            raise ValueError("节点不存在")
        detail = {"node": node, "context": self.read(folder / "context-packs" / (node_id + ".json")),
                  "output": self.read(folder / "artifacts" / (node_id + ".json"))}
        plan = self.read(folder / "execution-plan.json")
        if node_id == "planning_node":
            detail["plan"] = plan
        package_id = node.get("work_package_id")
        if package_id:
            detail["package"] = next((p for p in objects(plan.get("work_packages")) if p.get("id") == package_id), {})
        state = self.read(folder / "run-state.json")
        snapshot_uri = (state.get("bound_spec") or {}).get("snapshot_uri")
        if isinstance(snapshot_uri, str) and snapshot_uri:
            snapshot = self.read(resolve_within(self.root, snapshot_uri))
            detail["spec"] = {key: snapshot.get(key) for key in ("intent", "requirements", "acceptance_criteria")}
        attempts = []
        for path in (folder / "node-attempts").glob("*/dispatch.json"):
            dispatch = self.read(path)
            if dispatch.get("node_id") != node_id:
                continue
            attempts.append({"attempt": dispatch.get("attempt_number"), "generation": dispatch.get("generation"),
                             "status": dispatch.get("status"), "created_at": dispatch.get("created_at"),
                             "execution_id": dispatch.get("execution_id"),
                             "receipt": self.read(path.parent / "result.json")})
        detail["attempts"] = sorted(attempts, key=lambda x: (x.get("created_at") or ""))
        executions = self.executions().get((run_id, node_id), [])
        if execution_id:
            selected = next((e for e in executions if e["execution_id"] == execution_id), None)
            if not selected:
                raise ValueError("执行记录不属于此节点")
            execution_dir = safe_child(self.root / ".loop" / "harness" / "executions", execution_id, "execution_id")
            task_id = selected.get("task_id")
            task_path = safe_child(self.root / ".loop" / "harness" / "tasks", task_id, "task_id") / "task.json"
            execution = self.read(execution_dir / "execution.json")
            checkpoint_ref = execution.get("checkpoint_ref")
            checkpoint = {}
            if isinstance(checkpoint_ref, str) and checkpoint_ref:
                checkpoint = self.read(safe_child(execution_dir / "checkpoints", checkpoint_ref, "checkpoint_id").with_suffix(".json"))
            detail["harness"] = {"task": self.read(task_path), "execution": execution,
                                 "result": self.read(execution_dir / "result.json"),
                                 "messages": (checkpoint.get("state") or {}).get("messages", []),
                                 "pending_decision": (checkpoint.get("state") or {}).get("pending_decision")}
            model_calls = []
            for event in self.read(execution_dir / "events.jsonl", events=True):
                if event.get("event_type") == "model.call":
                    model_calls.append(event)
                elif (event.get("event_type") == "checkpoint.committed" and event.get("stage") == "model_response"
                      and event.get("checkpoint_id") and model_calls and model_calls[-1].get("status") == "succeeded"):
                    try:
                        saved = self.read(safe_child(execution_dir / "checkpoints", event["checkpoint_id"], "checkpoint_id").with_suffix(".json"))
                        model_calls[-1]["decision"] = (saved.get("state") or {}).get("pending_decision")
                    except ValueError:
                        pass
            detail["harness"]["model_calls"] = model_calls
        # 记录中可能包含工具输出及已知凭据，统一脱敏后返回本机界面。
        safe = redact_value(detail)
        secrets = [os.environ.get(name, "") for name in ("GLM_API_KEY", "CLM_API_KEY")]
        credential = Path.home() / ".config" / "loop-workspace" / "credentials.json"
        try:
            secrets.append(json.loads(credential.read_text(encoding="utf-8-sig")).get("GLM_API_KEY", ""))
        except (OSError, ValueError, AttributeError):
            pass
        encoded = json.dumps(safe, ensure_ascii=False)
        for secret in secrets:
            if isinstance(secret, str) and len(secret) >= 4:
                encoded = encoded.replace(secret, "[REDACTED]")
        return json.loads(encoded)

    def run(self, folder, state, spec, executions):
        run_id = state["run_id"]
        projection = None
        if (folder / "active-revision.json").is_file():
            from scheduler.workflow import RevisionStore
            bundle = RevisionStore(self.root, run_id).current()
            if bundle["binding"]["definition"].get("completion_ref") or not state.get("bound_spec"):
                from dashboard.workflows import project
                projection = project(self, folder, state, executions)
                if not state.get("bound_spec"):
                    return projection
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
                nodes[item["id"]] = pick(item, "id", "label", "agent", "work_package_id", "type", "requirements")
        for node in set(statuses) | {n for r, n in executions if r == run_id and n}:
            nodes.setdefault(node, {"id": node})
        for node, view in nodes.items():
            view.update(lifecycle=(state.get("node_states") or {}).get(node),
                        attempt=(state.get("attempts") or {}).get(node, 0),
                        status=statuses.get(node, "pending"), artifact=artifacts.get(node),
                        executions=executions.get((run_id, node), []))
        packages = [pick(p, "id", "title", "implementation_focus", "requirements", "acceptance_criteria")
                    for p in objects(plan.get("work_packages"))]
        result = dict(id=run_id, version=state["bound_spec"].get("version"), title=(spec.get("intent") or {}).get("summary"),
                    downloadable=(state.get("status") == "DONE" and (folder / "artifacts/delivery.zip").is_file()),
                    status=state.get("status"), error=state.get("last_error"), nodes=list(nodes.values()),
                    edges=[pick(e, "source", "target") for e in objects(graph.get("edges"))],
                    packages=packages, acceptance=criteria(spec, report),
                    evaluated=bool(report), events=self.read(folder / "events.jsonl", events=True))
        if projection:
            saved_nodes = {node["id"]: node for node in result["nodes"]}
            for node in projection["nodes"]:
                node["artifact"] = saved_nodes.get(node["id"], {}).get("artifact")
            result.update({key: projection[key] for key in ("workflow", "phases", "nodes", "edges", "wait", "reviews", "deliveries", "downloadable")})
        return result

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
                version = dict(version=spec.get("version"), title=title, acceptance=criteria(spec, {}))
                if path.name == "spec-snapshot.json" and path.parent.parent.parent.name == "published":
                    version.update(snapshot=spec, snapshot_uri=path.relative_to(self.root).as_posix())
                task["versions"].append(version)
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
            run = self.run(path.parent, state, spec, executions)
            run["snapshot_uri"] = str(binding.get("snapshot_uri", "")).replace(chr(92), "/")
            task["runs"].append(run)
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
            rows[key] = dict(id=key, title=item.get("summary") or item.get("scenario") or key,
                             requirement_ids=item.get("requirement_ids") or ([item["requirement_id"]] if item.get("requirement_id") else []),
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
        if path == "/api/node-detail":
            query = parse_qs(urlsplit(self.path).query)
            try:
                detail = Reader(self.server.workspace).node_detail(query.get("run", [""])[0],
                    query.get("node", [""])[0], query.get("execution", [None])[0])
                content = json.dumps(detail, ensure_ascii=False).encode()
            except (ValueError, KeyError, OSError):
                self.send_error(404)
                return
            mime = "application/json"
        elif path == "/api/board":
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
