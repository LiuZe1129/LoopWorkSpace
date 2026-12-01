# LoopWorkSpace
based on loop-engineer software workspace

## Harness 沙箱配置

CLI 和 GraphFlow 从项目根目录的 `config/sandbox.json` 读取 `mode`。缺少配置文件时采用 `system`。

| mode | 执行策略 |
| --- | --- |
| `system` | 默认使用 Windows AppContainer 和 Job Object。在不支持的系统上报告基础设施错误。 |
| `docker` | 固定使用 Docker，沿用现有镜像和资源配置。 |
| `docker-fallback` | 装配运行时时探测 Docker Engine；探测失败选择 Windows 后端。镜像缺失、工具失败或执行超时均不会触发跨后端重跑。 |

Windows x64 部署包需包含 `bin/loop-appcontainer.exe`。在部署根目录运行一次
`python scripts/prepare_windows_sandbox_tools.py`，从本机标准 CPython 安装准备只读工具包。
`windows_tools` 可指向已部署的同类目录。工具调用按名称在该目录解析，运行账户需要可加载的 Windows 用户配置文件和对任务目录设置 NTFS 权限的能力。
工具包包含 Python 标准库。其他任务依赖须随部署提供。每个 Attempt 共享一个工作区，工具返回时回收该次命令的子进程。
控制进程重启后原生任务无法原地续跑。异常退出时可能留下 AppContainer 配置和工作区授权。
切换模式后，旧记录仍按原后端身份校验。

随附启动器可从源码重建，命令为
`g++ -std=c++17 -municode -static -s harness/sandbox/windows_launcher.cpp -ladvapi32 -o bin/loop-appcontainer.exe`。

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
