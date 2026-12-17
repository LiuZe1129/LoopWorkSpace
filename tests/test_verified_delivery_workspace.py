import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from scheduler.workflows.software.delivery import package_build, verified_workspace


def manifest(files):
    rows = [{"path": path, "sha256": hashlib.sha256(data).hexdigest(), "size_bytes": len(data)}
            for path, data in sorted(files.items())]
    text = "\n".join(f"{r['path']}\0{r['sha256']}\0{r['size_bytes']}" for r in rows)
    return {"snapshot_id": "snapshot-" + hashlib.sha256(text.encode()).hexdigest()[:24], "files": rows}


class VerifiedWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.execution = self.root / ".loop/harness/executions/test"
        self.base = {"src/main.cpp": b"source", "Makefile": b"old", "dist/app": b"old binary"}
        self.after = {"src/main.cpp": b"source", "Makefile": b"new", "dist/app": b"new binary"}
        self._write()

    def tearDown(self):
        self.tmp.cleanup()

    def _write(self):
        before, after = manifest(self.base), manifest(self.after)
        after["base_snapshot"] = before["snapshot_id"]
        for name, value in [("workspace-snapshot", before), ("verified-workspace", after)]:
            folder = self.execution / name
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "manifest.json").write_text(json.dumps(value))
        config = self.execution / "workspace-snapshot/source/config/generated-files.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({"paths": ["Makefile", "dist"]}))
        for path, data in self.after.items():
            target = self.execution / "verified-workspace/source" / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        self.gate = {"execution_id": "test", "workspace_snapshot": before["snapshot_id"],
                     "verified_snapshot": after["snapshot_id"]}

    def test_declared_generated_changes_are_permitted_and_packaged(self):
        folder, info = verified_workspace(self.root, self.gate)
        expected = {f["path"][5:]: f["sha256"] for f in info["files"] if f["path"].startswith("dist/")}
        package_build(folder / "source/dist", self.root / "delivery.zip", expected)
        (folder / "source/dist/app").write_bytes(b"tampered")
        with self.assertRaises(ValueError):
            package_build(folder / "source/dist", self.root / "tampered.zip", expected)

    def test_source_change_is_rejected(self):
        self.after["src/main.cpp"] = b"modified"
        self._write()
        with self.assertRaisesRegex(ValueError, "source|Source"):
            verified_workspace(self.root, self.gate)

    def test_undeclared_change_is_rejected(self):
        self.after["README.md"] = b"unexpected"
        self._write()
        with self.assertRaisesRegex(ValueError, "undeclared"):
            verified_workspace(self.root, self.gate)

    def test_manifest_tampering_is_rejected(self):
        path = self.execution / "verified-workspace/manifest.json"
        data = json.loads(path.read_text())
        data["files"][0]["sha256"] = "bad"
        path.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "integrity"):
            verified_workspace(self.root, self.gate)


if __name__ == "__main__":
    unittest.main()
