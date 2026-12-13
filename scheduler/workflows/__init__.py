"""工作流包注册项；新增业务只增加包与注册项。"""
RESTORE_PACKAGES = {
    "local-report": "scheduler.workflows.report_publication:restore",
    "software-delivery": "scheduler.workflows.software.publication:restore",
}
