"""公共 Harness 委托服务：每次节点尝试最多一个 Task。"""
from contextlib import contextmanager
from contextvars import ContextVar

_ACTIVE_DISPATCH = ContextVar("node_dispatch", default=None)


@contextmanager
def dispatch_scope(store, context, role, *, replay=False):
    token = _ACTIVE_DISPATCH.set((store, context, role, replay))
    try:
        yield
    finally:
        _ACTIVE_DISPATCH.reset(token)


def submit_task(runner, task, profile):
    active = _ACTIVE_DISPATCH.get()
    if active is None:
        # Historical direct adapter calls are not scheduler dispatches.
        return runner.run(task, profile)
    store, context, role, replay = active
    allowed = set(role.allowed_tools)
    if not set(task.permissions.tools) <= allowed:
        raise ValueError("Task permissions exceed the registered role")
    if not set(task.permissions.tools) <= set(profile.tools):
        raise ValueError("Task permissions exceed the execution profile")
    requested = context.node.get("allowed_tools")
    if requested is not None and not set(task.permissions.tools) <= set(requested):
        raise ValueError("Task permissions exceed node authorization")
    if replay:
        from harness.persistence import ResultStore
        record = store.load(context.run_id, context.attempt_id)
        previous, current = dict(record["task_contract"]), task.to_dict()
        previous.pop("created_at", None)
        current.pop("created_at", None)
        if previous != current:
            raise ValueError("recovery Task differs from the dispatched contract")
        result = ResultStore(context.root).load_result(record["execution_id"])
        if result.task_id != record["task_id"] or result.attempt_id != record["harness_attempt_id"]:
            raise ValueError("recovery result association mismatch")
        return result
    store.claim_task(context.run_id, context.attempt_id, task)
    return runner.run(
        task, profile,
        on_created=lambda execution, attempt: store.link_execution(
            context.run_id, context.attempt_id, execution, attempt),
    )


def current_attempt_id():
    active = _ACTIVE_DISPATCH.get()
    return active[1].attempt_id if active else None
