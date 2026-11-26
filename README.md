# LoopWorkSpace
based on loop-engineer software workspace

## Documentation

- [Harness Agent-Loop MVP 建设与评审基线](documentation/agent-loop-mvp-review-baseline.md)
- [SPEC-GraphFlow 当前缺陷与 MVP 差距评审](documentation/spec-graphflow-current-gap-review.md)
- [当前 SPEC-GraphFlow 与目标 Agent-Harness 架构对比](documentation/architecture-current-vs-agent-harness.md)
- [Agent-Harness MVP 详细修改计划](documentation/agent-harness-mvp-implementation-plan.md)
- [项目路径树与 Harness 文件定位](documentation/project-path-tree-harness-positioning.md)

## Agent-Harness MVP

Harness 正式入口固定使用版本化 AgentProfile、Model Gateway、Tool Policy 和 Docker
Sandbox；Docker 不可用时生成 `infrastructure` 失败结果，不回退宿主 Shell。
任务源码默认使用本地现有工程的启动时快照，不要求固定 Git commit；只有确定性验收通过且
源文件哈希未发生并发变化时，ChangeSet 才会原子回写本地工程。

在仓库根目录初始化正式执行使用的 AgentProfile 和绑定：

```powershell
python -B -m scripts.bootstrap_harness_profiles
```

脚本为 `gate-auto`、`test-agent`、`client-dev`、`frontend-dev` 和 `backend-dev` 生成本地配置。
默认使用 `gpt-6.1-terra`。更换模型或更新角色提示词时，用 `--model`（如需）和新的
`--version` 生成新版本并更新这五个角色的默认绑定。正式执行还需要可用的 Docker 和
通过本地环境注入的 `OPENAI_API_KEY`。

大华客户端新建运行时使用 [v3 SpecSnapshot](specs/dahua-client/published/dahua-client-mvp/v3/spec-snapshot.json)。
人工登录验收 `ACC-INIT-002` 使用 `secret://dahua-test-device/login`。
测试设备负责人在团队授权的凭据系统中管理设备地址、端口和临时登录凭据，
验收人按引用取用并在提交截图、日志或录像前脱敏。若旧凭据仍有效，请轮换或吊销。

```powershell
python -m harness.cli --help
python -m harness.cli task-state <execution_id>
python -m harness.cli task-timeline <execution_id>
python -m harness.cli task-metrics <execution_id>
python -m harness.cli evaluation-compare <baseline-report.json> <candidate-report.json>
```

生产环境建议使用不可变镜像摘要：

```powershell
$env:HARNESS_DOCKER_IMAGE = "registry.example/loop-harness@sha256:<digest>"
$env:HARNESS_REQUIRE_IMAGE_DIGEST = "true"
python -m scheduler.main execute <run_id>
```

本地发布门禁：

```powershell
python -B scripts/check_harness_comments.py
python -B scripts/check_harness_release_gate.py
python -B -m unittest discover -s tests -p "test_*.py"
```
