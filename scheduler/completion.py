"""业务验收与本地交付回执；只导出当前有效尝试中的产物快照。"""
from copy import deepcopy
from pathlib import Path
import hashlib
import os
import re
from uuid import uuid4

from harness.persistence.atomic import _atomic_write_json
from .runs import GraphRunStore, read_json, relative_to_root
from .workflow import RevisionStore
from .node_attempts import NodeAttemptStore, content_hash
from .path_security import resolve_within, safe_child

def file_hash(path):
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()

class CompletionContext:
    def __init__(self, root, state, bundle):
        self.root, self.state, self.bundle = Path(root).resolve(), state, bundle
        self.attempts = NodeAttemptStore(root)

    def receipt(self, node):
        if node not in self.state.completed_nodes:
            raise ValueError("acceptance requires a completed producer")
        record = self.attempts.latest(self.state, node)
        if record is None or self.attempts.result(self.state.run_id, record["attempt_id"]).status != "success":
            raise ValueError("acceptance producer has no successful receipt")
        return record, read_json(self.root / record["result_ref"])

    def artifact(self, node, *, suffix=None, kind=None):
        record, receipt = self.receipt(node)
        matches = [(i, a) for i, a in enumerate(receipt["artifacts"])
                   if (suffix is None or a["path"].endswith(suffix)) and (kind is None or a["type"] == kind)]
        if len(matches) != 1:
            raise ValueError("acceptance artifact is missing or ambiguous")
        index, artifact = matches[0]
        return index, resolve_within(self.root, artifact["path"])

class CompletionService:
    def __init__(self, root, run_id):
        self.root = Path(root).resolve()
        self.run_id = run_id
        self.directory = GraphRunStore(root).run_dir(run_id)

    def identity(self, state, bundle):
        attempts = NodeAttemptStore(self.root)
        return {"run_id": self.run_id, "generation": state.generation,
                "graph_revision": bundle["revision_id"], "binding_hash": bundle["binding_hash"],
                "input_hash": bundle["binding"]["input_hash"],
                "attempts": {n: attempts.latest(state, n)["attempt_id"] for n in state.completed_nodes}}

    def validate(self, pointer, state, bundle):
        if not isinstance(pointer, dict) or not {"path", "content_hash", "identity_hash"} <= pointer.keys():
            raise ValueError("missing delivery receipt")
        receipt = read_json(resolve_within(self.directory, pointer["path"]))
        if (content_hash(receipt) != pointer["content_hash"] or receipt["identity"] != self.identity(state, bundle)
                or pointer["identity_hash"] != content_hash(receipt["identity"])):
            raise ValueError("stale or invalid delivery receipt")
        context = CompletionContext(self.root, state, bundle)
        for node in state.completed_nodes:
            context.receipt(node)
        if receipt["validator"] != bundle["binding"]["definition"]["completion_ref"]:
            raise ValueError("acceptance validator version mismatch")
        if state.status == "DONE":
            manifest = self.directory / "evidence-manifest.json"
            ref = state.runtime.get("evidence_manifest", {})
            if not manifest.is_file() or ref.get("sha256") != file_hash(manifest):
                raise ValueError("missing or changed evidence manifest")
            payload = read_json(manifest)
            for entry in [*payload["artifacts"], *payload["run_files"]]:
                path = resolve_within(self.root, entry["path"])
                if not path.is_file() or "sha256:" + file_hash(path) != entry["sha256"]:
                    raise ValueError("missing or changed acceptance evidence")
        if not receipt["checks"] or any(c["passed"] is not True for c in receipt["checks"]):
            raise ValueError("acceptance is incomplete")
        for item in receipt["deliverables"]:
            path = resolve_within(self.directory, item["path"])
            if not path.is_file() or file_hash(path) != item["sha256"]:
                raise ValueError("delivery artifact integrity failure")
        return receipt

    def complete(self, state, registry):
        bundle = RevisionStore(self.root, self.run_id).current()
        reference = bundle["binding"]["definition"].get("completion_ref")
        if reference is None:
            return None
        identity = self.identity(state, bundle)
        key = content_hash(identity)
        pointer_path = self.directory / "delivery-receipt.json"
        if pointer_path.is_file():
            pointer = read_json(pointer_path)
            if pointer.get("identity_hash") == key:
                self.validate(pointer, state, bundle)
                return pointer
        callback = registry.resolve_completion(reference)
        context = CompletionContext(self.root, state, bundle)
        outcome = callback(context)
        checks = []
        ids = set()
        for check in outcome["checks"]:
            if not isinstance(check["id"], str) or not check["id"] or check["id"] in ids or check["passed"] is not True:
                raise ValueError("business acceptance failed: " + str(check.get("id")))
            ids.add(check["id"])
            record, receipt = context.receipt(check["node"])
            checks.append({**check, "attempt_id": record["attempt_id"], "validator": reference,
                           "evidence": deepcopy(receipt["artifacts"])})
        if not checks or not outcome["deliverables"]:
            raise ValueError("acceptance checks and local deliverables are required")
        delivered = []
        ids = set()
        for item in outcome["deliverables"]:
            id = item["id"]
            if id in ids:
                raise ValueError("duplicate delivery id")
            ids.add(id)
            filename = item["filename"]
            if not isinstance(filename, str) or not filename or any(c in filename for c in '/\\:\r\n"') or filename in {".", ".."}:
                raise ValueError("invalid delivery filename")
            if not re.fullmatch(r"[a-zA-Z0-9.+-]+/[a-zA-Z0-9.+-]+", item["media_type"]):
                raise ValueError("invalid delivery media type")
            record, receipt = context.receipt(item["node"])
            source = receipt["artifacts"][item["artifact_index"]]
            source_path = resolve_within(self.root, source["path"])
            directory = safe_child(self.directory / "deliveries" / key[:24], id, "delivery_id")
            target = resolve_within(directory, filename)
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists() or file_hash(target) != source["sha256"]:
                temporary = target.with_name(".tmp-" + uuid4().hex[:12])
                try:
                    with source_path.open("rb") as stream, temporary.open("wb") as output:
                        import shutil
                        shutil.copyfileobj(stream, output)
                        output.flush()
                        os.fsync(output.fileno())
                    if file_hash(temporary) != source["sha256"]:
                        raise ValueError("delivery source changed during export")
                    os.replace(temporary, target)
                finally:
                    temporary.unlink(missing_ok=True)
            delivered.append({"id": id, "filename": filename, "media_type": item["media_type"],
                              "path": target.relative_to(self.directory).as_posix(),
                              "sha256": source["sha256"], "size": target.stat().st_size,
                              "node": item["node"], "attempt_id": record["attempt_id"]})
        receipt = {"schema_version": "1.0", "identity": identity, "validator": reference,
                   "checks": checks, "deliverables": delivered}
        path = self.directory / "completions" / (key + ".json")
        _atomic_write_json(path, receipt)
        pointer = {"identity_hash": key, "path": path.relative_to(self.directory).as_posix(),
                   "content_hash": content_hash(receipt)}
        _atomic_write_json(pointer_path, pointer)
        self.validate(pointer, state, bundle)
        return pointer

def load_delivery(root, run_id, delivery_id=None):
    store = GraphRunStore(root)
    with store.dispatch_lock(run_id):
        state = store.read_state(run_id)
        if state.status != "DONE":
            raise ValueError("delivery is not complete")
        directory = store.run_dir(run_id)
        pointer = read_json(directory / "delivery-receipt.json")
        if pointer != state.runtime.get("delivery_receipt"):
            raise ValueError("delivery receipt is not committed")
        receipt = CompletionService(root, run_id).validate(pointer, state, RevisionStore(root, run_id).current())
        items = [item for item in receipt["deliverables"] if delivery_id is None or item["id"] == delivery_id]
        if len(items) != 1:
            raise ValueError("select a valid delivery id")
        return resolve_within(directory, items[0]["path"]), items[0], receipt
