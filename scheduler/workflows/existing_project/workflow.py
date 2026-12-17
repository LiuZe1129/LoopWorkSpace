"""注册已有项目增量交付图定义；具体节点处理器需由运行时显式装配。"""
from scheduler.workflow import WorkflowDefinition

from .graph import build_graph


def register_existing_project_workflow(registry):
    """注册固定版本的图提供者；缺少节点处理器时编译器会拒绝运行。"""
    registry.register_provider("existing_project.compiler", "1.0.0",
        lambda inputs: build_graph(inputs["plan"], sdk_required=inputs.get("sdk_required", True)))
    return registry.register_definition(WorkflowDefinition(
        "existing-project-delivery", "1.0.0", {"id": "existing_project.compiler", "version": "1.0.0"},
        input_schema={"type": "object", "required": ["plan"], "properties": {
            "plan": {"type": "object"}, "sdk_required": {"type": "boolean"}}},
        metadata={"title": "已有项目增量交付", "phases": [
            {"id": "discovery", "label": "需求与基线"},
            {"id": "analysis", "label": "源码与 SDK 分析"},
            {"id": "design", "label": "影响与设计"},
            {"id": "execution", "label": "开发与测试"},
            {"id": "verification", "label": "集成与验收"},
            {"id": "delivery", "label": "交付"},
        ]}))
