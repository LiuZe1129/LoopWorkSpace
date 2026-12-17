"""软件 Task 构造器，只解释软件需求与验收规则。"""
import hashlib
from pathlib import Path
from typing import Any
from ...runs import RunState
from ...gate_auto import build_harness_acceptance
from ...specs import load_spec_snapshot
from .bindings import runtime_roles
from ...delegation import current_attempt_id
from harness.contracts import InputMaterial, TaskSource, Task, TaskBudget, TaskPermissions, WorkspaceConfig
from harness.integration import AgentProfile

class SoftwareTaskBuilder:
    def __init__(self, root):
        self.root = root

    def __call__(self, context, profile):
        return self._build_task(*context.legacy_args(), profile)

    def _build_task(
        self,
        run_id: str,
        graph: dict[str, Any],
        state: RunState,
        node_payload: dict[str, Any],
        profile: AgentProfile,
    ) -> Task:
        node_id = str(node_payload["id"])
        identity = f"{current_attempt_id() or state.generation}:{run_id}:{state.bound_spec.content_hash}:{node_id}:{state.attempts.get(node_id, 0)}"
        digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]
        contract = runtime_roles().get(str(node_payload.get("agent") or ""))
        tools = self._map_tools(contract.allowed_tools if contract else [], profile.tools)
        if node_payload.get("allowed_tools") is not None:
            tools = tuple(sorted(set(tools).intersection(node_payload["allowed_tools"])))
        context_ref = node_payload.get("context_pack_path")
        acceptance = node_payload.get("harness_acceptance", [])
        if not isinstance(acceptance, list) or not acceptance:
            acceptance = build_harness_acceptance(
                self.root,
                state,
                node_id,
                list(node_payload.get("acceptance_criteria", []) or []),
            )
        objective = str(
            node_payload.get("implementation_focus")
            or node_payload.get("label")
            or f"Execute GraphFlow node {node_id}"
        )
        materials = {}
        if graph.get("nodes"):
            snapshot = load_spec_snapshot(self.root / state.bound_spec.snapshot_uri)
            requirements = set(node_payload.get("requirements", []))
            criteria = set(node_payload.get("acceptance_criteria", []))
            for rule in snapshot.payload.get("acceptance_criteria", []):
                if isinstance(rule, dict) and (rule.get("requirement_id") in requirements or
                        requirements.intersection(rule.get("requirement_ids", []))):
                    criteria.add(rule.get("id"))
            materials = {
                "intent": snapshot.payload.get("intent"),
                "requirements": [r for r in snapshot.payload.get("requirements", [])
                                 if isinstance(r, dict) and r.get("id") in requirements],
                "acceptance": [r for r in snapshot.payload.get("acceptance_criteria", [])
                               if isinstance(r, dict) and r.get("id") in criteria],
                "constraints": snapshot.payload.get("constraints", []),
                "build_output": snapshot.payload.get("product_shape", {}).get("build_output", "dist"),
            }
            if node_payload["type"] == "implementation":
                objective += (
                    "\nWork only on this Task's requirements and related acceptance criteria. "
                    "Inspect only the files needed, then run the related acceptance checks directly. "
                    "If they pass and the deliverable exists, immediately return complete with the "
                    "actual check result. Otherwise implement the missing behavior, build the deliverable "
                    "in build_output, and rerun the related checks. Other work packages have their own nodes."
                )
            else:
                objective += ("\nInspect only what is necessary for the bound acceptance criteria. "
                              "Harness independently runs the bound acceptance rules after complete. "
                              "Do not add unrequested tests or reports. When ready, immediately return "
                              "complete with a concise, truthful summary; do not claim validation passed "
                              "before Harness executes it. Preserve the build and criteria.")


        workspace = WorkspaceConfig(writeback="none") if node_id == "final_gate_node" else WorkspaceConfig()
        return Task(
            task_type="software.node",
            source_ref=TaskSource("graphflow", f"{run_id}/{node_id}"),
            payload=materials,
            input_materials=() if context_ref is None else (InputMaterial("context.json", str(context_ref)),),
            workspace=workspace,
            task_id=f"task-{digest}",
            graph_run_id=run_id,
            node_id=node_id,
            objective=objective,
            agent_profile=profile.to_ref(),
            permissions=TaskPermissions(tools=tools),
            budget=self._budget(node_payload),
            input_refs=() if context_ref is None else (str(context_ref),),
            acceptance=tuple(dict(item) for item in acceptance if isinstance(item, dict)),
            version_set={
                "graph_schema": str(graph.get("schema_version", "unknown")),
                "spec_id": state.bound_spec.spec_id,
                "spec_version": str(state.bound_spec.version),
                "spec_hash": state.bound_spec.content_hash,
                **({"clean_declared_cmake_cache": "true"} if node_payload.get("type") == "test" or node_id == "final_gate_node" else {}),
            },
        )

    def _map_tools(self, graph_tools: list[str], profile_tools: tuple[str, ...]) -> tuple[str, ...]:
        mapped: set[str] = set()
        for name in graph_tools:
            if name.startswith("read_"):
                mapped.add("read_file")
            elif name in {"write_json", "code_edit"}:
                mapped.add("write_file")
            elif name.startswith("shell_"):
                mapped.add("shell_exec")
        return tuple(sorted(mapped.intersection(profile_tools)))

    def _budget(self, node_payload: dict[str, Any]) -> TaskBudget:
        payload = node_payload.get("harness_budget")
        return TaskBudget.from_dict(payload) if isinstance(payload, dict) else TaskBudget()

