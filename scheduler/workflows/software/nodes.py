"""软件节点的确定性执行实现，状态提交由公共调度器负责。"""
from __future__ import annotations
from pathlib import Path
from typing import Any
from ...node_contracts import NodeResult as NodeExecutionResult
from ...runs import GraphRunStore, RunState, relative_to_root, utc_now, write_json
from ...gate_auto import run_gate_checks, serialize_check_results
from ...conformance import generate_conformance_report
from ...spec_change import create_spec_change_request, scr_artifact_ref

class SoftwareNodeHandlers:
    def __init__(self, root, execution_mode):
        self.root = root
        self.store = GraphRunStore(root)
        self.execution_mode = execution_mode

    def execute_gate_node(self, run_id: str, state: RunState, node_payload: dict[str, Any]) -> NodeExecutionResult:
        checks = run_gate_checks(
            self.root,
            state,
            node_payload["id"],
            allow_host_shell=self.execution_mode == "mock",
        )
        verdict = "PASS" if all(check.passed for check in checks) else "FAIL"
        path = self.store.run_dir(run_id) / "artifacts" / f"{node_payload['id']}.json"
        write_json(
            path,
            {
                "run_id": run_id,
                "node_id": node_payload["id"],
                "node_type": node_payload["type"],
                "agent": node_payload.get("agent"),
                "status": "success" if verdict == "PASS" else "failed",
                "verdict": verdict,
                "checks": serialize_check_results(checks),
                "completed_at": utc_now(),
                "summary": f"{node_payload['id']} {'passed' if verdict == 'PASS' else 'failed'} gate checks",
            },
        )
        if verdict != "PASS":
            return NodeExecutionResult(
                status="failed",
                summary=f"{node_payload['id']} failed gate checks",
                error=f"{node_payload['id']} failed gate checks",
            )
        return self.artifact_result(node_payload["id"], "gate-result", path, f"Gate result for {node_payload['id']}")

    def execute_test_node(self, run_id: str, state: RunState, node_payload: dict[str, Any]) -> NodeExecutionResult:
        checks = run_gate_checks(
            self.root,
            state,
            node_payload["id"],
            acceptance_ids=list(node_payload.get("acceptance_criteria", []) or []),
            allow_host_shell=self.execution_mode == "mock",
        )
        verdict = "PASS" if all(check.passed for check in checks) else "FAIL"
        path = self.store.run_dir(run_id) / "artifacts" / f"{node_payload['id']}.json"
        write_json(
            path,
            {
                "run_id": run_id,
                "node_id": node_payload["id"],
                "node_type": node_payload["type"],
                "agent": node_payload.get("agent"),
                "status": "success" if verdict == "PASS" else "failed",
                "verdict": verdict,
                "checks": serialize_check_results(checks),
                "acceptance_criteria": list(node_payload.get("acceptance_criteria", []) or []),
                "completed_at": utc_now(),
                "summary": f"{node_payload['id']} {'passed' if verdict == 'PASS' else 'failed'} test checks",
            },
        )
        if verdict != "PASS":
            return NodeExecutionResult(
                status="failed",
                summary=f"{node_payload['id']} failed test checks",
                error=f"{node_payload['id']} failed test checks",
            )
        return self.artifact_result(node_payload["id"], "test-result", path, f"Test result for {node_payload['id']}")

    def execute_review_node(self, run_id: str, node_payload: dict[str, Any]) -> NodeExecutionResult:
        """Deterministic fallback for delivery_review_node.

        Always returns APPROVE.  A real review agent (plugged in via
        ``agent_handlers["review-agent"]``) can return ``status="l3_review"``
        to trigger the ``AWAITING_HUMAN`` pause path (see
        ``await_human_review`` / ``resume_human_review``), or
        ``status="failed"`` to trigger retry / escalation.
        """
        path = self.store.run_dir(run_id) / "artifacts" / f"{node_payload['id']}.json"
        write_json(
            path,
            {
                "run_id": run_id,
                "node_id": node_payload["id"],
                "node_type": node_payload["type"],
                "agent": node_payload.get("agent"),
                "status": "success",
                "verdict": "APPROVE",
                "execution_mode": "mock",
                "issues": [],
                "completed_at": utc_now(),
                "summary": f"{node_payload['id']} approved by deterministic review handler",
            },
        )
        return self.artifact_result(node_payload["id"], "review-result", path, f"Review result for {node_payload['id']}")

    def execute_deploy_node(self, run_id: str, node_payload: dict[str, Any]) -> NodeExecutionResult:
        path = self.store.run_dir(run_id) / "artifacts" / f"{node_payload['id']}.json"
        write_json(
            path,
            {
                "run_id": run_id,
                "node_id": node_payload["id"],
                "node_type": node_payload["type"],
                "agent": node_payload.get("agent"),
                "status": "success",
                "deploy": {"success": True, "environment": "local-deterministic"},
                "execution_mode": "mock",
                "completed_at": utc_now(),
                "summary": f"{node_payload['id']} produced deterministic deploy evidence",
            },
        )
        return self.artifact_result(node_payload["id"], "deploy-result", path, f"Deploy result for {node_payload['id']}")

    def execute_conformance_node(
        self,
        run_id: str,
        graph: dict[str, Any],
        state: RunState,
        node_payload: dict[str, Any],
    ) -> NodeExecutionResult:
        report = generate_conformance_report(self.root, run_id, graph, state.completed_nodes)
        if report.issues:
            error = "; ".join(f"{issue.code}: {issue.message}" for issue in report.issues)
            return NodeExecutionResult(status="failed", summary="conformance report generation failed", error=error)
        status = str(report.payload["overall"])
        if status == "UNVERIFIED":
            # Evidence is missing or unverifiable — the spec-to-evidence mapping
            # has a gap, so raise a SpecChangeRequest for the spec owner.
            scr = create_spec_change_request(
                self.root,
                state,
                raised_by=node_payload.get("agent") or node_payload["id"],
                request_type="spec_gap",
                reason=f"conformance {status}: required evidence is missing or unverifiable",
                affected_nodes=[node_payload["id"]],
                evidence_refs=[relative_to_root(self.root, report.path)] if report.path else [],
                conformance_report=report.payload,
            )
            if scr.issues:
                error = "; ".join(f"{issue.code}: {issue.message}" for issue in scr.issues)
                return NodeExecutionResult(status="failed", summary="SpecChangeRequest generation failed", error=error)
            assert scr.path is not None
            return NodeExecutionResult(
                status="spec_change",
                summary=f"conformance {status}; SpecChangeRequest raised",
                artifacts=[
                    {
                        "type": "conformance-report",
                        "path": relative_to_root(self.root, report.path),
                        "description": "Conformance report",
                    },
                    scr_artifact_ref(self.root, scr.path),
                ],
                error=f"conformance {status}",
            )
        if status == "FAIL":
            # Spec defect: requirement has no acceptance coverage, or automated
            # acceptance has empty check/expect. This is an acceptance_bug, not
            # a spec_gap — the spec itself is defective and must be revised.
            scr = create_spec_change_request(
                self.root,
                state,
                raised_by=node_payload.get("agent") or node_payload["id"],
                request_type="acceptance_bug",
                reason=f"conformance {status}: spec defect detected (orphan requirement or empty automated acceptance)",
                affected_nodes=[node_payload["id"]],
                evidence_refs=[relative_to_root(self.root, report.path)] if report.path else [],
                conformance_report=report.payload,
            )
            if scr.issues:
                error = "; ".join(f"{issue.code}: {issue.message}" for issue in scr.issues)
                return NodeExecutionResult(status="failed", summary="SpecChangeRequest generation failed", error=error)
            assert scr.path is not None
            return NodeExecutionResult(
                status="spec_change",
                summary=f"conformance {status}; SpecChangeRequest raised (acceptance_bug)",
                artifacts=[
                    {
                        "type": "conformance-report",
                        "path": relative_to_root(self.root, report.path),
                        "description": "Conformance report",
                    },
                    scr_artifact_ref(self.root, scr.path),
                ],
                error=f"conformance {status}",
            )
        # PASS or GAP_FOUND: proceed to delivery review. A GAP_FOUND here means
        # the deterministic layer found a citable, structural gap (e.g. a core
        # intent document is missing) — it is recorded in the conformance
        # report's ``intent_audit`` section and handed to the review agent,
        # which performs the semantic intended-vs-implemented comparison and
        # decides REJECT (-> RETRY) or APPROVE. Intent-implementation gaps are
        # an implementation/documentation problem, not a spec gap, so they do
        # not raise a SpecChangeRequest.
        assert report.path is not None
        return self.artifact_result(node_payload["id"], "conformance-report", report.path, "Conformance report")

    def execute_design_spec_node(
        self,
        run_id: str,
        state: RunState,
        node_payload: dict[str, Any],
    ) -> NodeExecutionResult:
        from ...design_spec import generate_minimal_design_spec, write_design_spec

        spec = generate_minimal_design_spec(self.root, run_id)
        spec_path = write_design_spec(self.root, run_id, spec.payload)
        artifact_path = self.store.run_dir(run_id) / "artifacts" / f"{node_payload['id']}.json"
        write_json(
            artifact_path,
            {
                "run_id": run_id,
                "node_id": node_payload["id"],
                "node_type": node_payload["type"],
                "agent": node_payload.get("agent"),
                "status": "success",
                "design_spec_path": relative_to_root(self.root, spec_path),
                "completed_at": utc_now(),
                "summary": f"{node_payload['id']} produced design-spec.json",
            },
        )
        return NodeExecutionResult(
            status="success",
            summary=f"{node_payload['id']} produced design-spec.json",
            artifacts=[
                {
                    "type": "node-result",
                    "path": relative_to_root(self.root, artifact_path),
                    "description": f"Design spec result for {node_payload['id']}",
                }
            ],
        )

    def execute_design_gate_node(
        self,
        run_id: str,
        state: RunState,
        node_payload: dict[str, Any],
    ) -> NodeExecutionResult:
        from ...design_spec import run_design_gate_checks, serialize_design_gate_checks

        checks = run_design_gate_checks(self.root, run_id)
        verdict = "PASS" if all(check.passed for check in checks) else "FAIL"
        path = self.store.run_dir(run_id) / "artifacts" / f"{node_payload['id']}.json"
        write_json(
            path,
            {
                "run_id": run_id,
                "node_id": node_payload["id"],
                "node_type": node_payload["type"],
                "agent": node_payload.get("agent"),
                "status": "success" if verdict == "PASS" else "failed",
                "verdict": verdict,
                "checks": serialize_design_gate_checks(checks),
                "completed_at": utc_now(),
                "summary": f"{node_payload['id']} {'passed' if verdict == 'PASS' else 'failed'} design gate checks",
            },
        )
        if verdict != "PASS":
            return NodeExecutionResult(
                status="failed",
                summary=f"{node_payload['id']} failed design gate checks",
                error=f"{node_payload['id']} failed design gate checks",
            )
        return self.artifact_result(node_payload["id"], "gate-result", path, f"Design gate result for {node_payload['id']}")

    def execute_drg_compile_node(
        self,
        run_id: str,
        state: RunState,
        node_payload: dict[str, Any],
    ) -> NodeExecutionResult:
        """DRG compile node — P1: refine plan from design spec + recompile graph.

        When the design spec is "rich" (has api_contracts, data_model, or
        extra component_boundaries), the execution plan is refined and the
        graph is recompiled.  The ``run()`` loop hot-reloads the graph
        after this node completes.

        When the design spec is minimal (deterministic fallback), no
        refinement occurs — the existing graph stays unchanged, preserving
        backward compatibility with stub-based tests.
        """
        from ...plans import refine_plan_from_design_spec

        from ...workflow import RevisionStore
        bound_revision = RevisionStore(self.root, run_id).current()
        refined, plan = refine_plan_from_design_spec(self.root, run_id, persist=bound_revision is None)

        if refined:
            from ...drg import compile_execution_graph

            graph_result = compile_execution_graph(self.root, run_id, plan_override=plan)
            if graph_result.issues:
                error = "; ".join(issue.message for issue in graph_result.issues)
                return NodeExecutionResult("failed", "refined graph compilation failed", error=error)

        artifact_path = self.store.run_dir(run_id) / "artifacts" / f"{node_payload['id']}.json"
        write_json(
            artifact_path,
            {
                "run_id": run_id,
                "node_id": node_payload["id"],
                "node_type": node_payload["type"],
                "agent": node_payload.get("agent"),
                "status": "success",
                "plan_refined": refined,
                "wp_count": len(plan.work_packages) if refined else None,
                "completed_at": utc_now(),
                "summary": (
                    f"{node_payload['id']} refined plan from design spec "
                    f"({len(plan.work_packages)} WPs)"
                    if refined
                    else f"{node_payload['id']} completed (no refinement — minimal design spec)"
                ),
            },
        )
        return NodeExecutionResult(
            status="success",
            summary=f"{node_payload['id']} completed",
            artifacts=[
                {
                    "type": "node-result",
                    "path": relative_to_root(self.root, artifact_path),
                    "description": f"DRG compile result for {node_payload['id']}",
                }
            ],
        )

    def execute_done_node(self, run_id: str, node_payload: dict[str, Any]) -> NodeExecutionResult:
        """done_node is a terminal marker node.

        Writes a minimal artifact (with ``terminal_marker: True``) for
        tool-contract compliance.  The actual DONE state transition
        (``state.status = "DONE"``, evidence manifest generation, event
        logging) is handled by the post-loop check in ``run()``, NOT here.
        This resolves the "double definition" issue (漏洞6): the node
        handler only records that the terminal marker was reached, while
        the post-loop check is the sole authority for the DONE transition.
        """
        path = self.store.run_dir(run_id) / "artifacts" / f"{node_payload['id']}.json"
        write_json(
            path,
            {
                "run_id": run_id,
                "node_id": node_payload["id"],
                "node_type": node_payload["type"],
                "agent": node_payload.get("agent"),
                "status": "success",
                "terminal_marker": True,
                "completed_at": utc_now(),
                "summary": f"{node_payload['id']} terminal marker reached",
            },
        )
        return NodeExecutionResult(
            status="success",
            summary=f"{node_payload['id']} terminal marker reached",
            artifacts=[
                {
                    "type": "node-result",
                    "path": relative_to_root(self.root, path),
                    "description": f"Terminal marker for {node_payload['id']}",
                }
            ],
        )

    def artifact_result(self, node_id: str, artifact_type: str, path: Path, description: str) -> NodeExecutionResult:
        return NodeExecutionResult(
            status="success",
            summary=f"{node_id} completed",
            artifacts=[
                {
                    "type": artifact_type,
                    "path": relative_to_root(self.root, path),
                    "description": description,
                }
            ],
        )

    def write_node_result(self, run_id: str, node_payload: dict[str, Any]) -> Path:
        path = self.store.run_dir(run_id) / "artifacts" / f"{node_payload['id']}.json"
        write_json(
            path,
            {
                "run_id": run_id,
                "node_id": node_payload["id"],
                "node_type": node_payload["type"],
                "agent": node_payload.get("agent"),
                "status": "success",
                "execution_mode": "mock",
                "completed_at": utc_now(),
                "summary": f"{node_payload['id']} completed by deterministic executor",
            },
        )
        return path

    def missing_handler_result(self, node_payload: dict[str, Any]) -> NodeExecutionResult:
        """在 Harness 入口缺少真实 Handler 时返回失败，阻止流程伪造成功 Artifact。"""
        node_id = str(node_payload.get("id", "unknown"))
        agent = str(node_payload.get("agent", "unassigned"))
        message = (
            f"no real handler registered for node {node_id} (agent={agent}); "
            "harness execution is fail-closed"
        )
        return NodeExecutionResult(status="failed", summary=message, error=message)

