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

## 从发布到本地交付

在目标项目根目录运行 `python -m scheduler.main --root . publish-spec <草案路径>`。同一已发布快照重复提交会复用运行。仅需发布快照时可加 `--publish-only`。生产执行需要已配置的 Harness 角色、模型和沙箱。每项自动验收须提供 check 和 expect，缺少规则会产生规格变更请求。

实现任务应生成项目构建输出。默认目录为 dist，可通过快照的 product_shape.build_output 指定项目内的专用目录。最终门禁重新执行验收，部署节点从通过验收的工程快照打包并核对文件哈希。运行达到 DONE 后，本地看板运行详情提供 ZIP 下载。CLI 的退出码 0、1、2 分别表示完成、失败和等待输入（执行及恢复命令）。

当前图是软件交付模板，含固定治理节点和按工作包展开的实现、测试节点。NodeHandler 是接收 run_id、graph、state、node 并返回 NodeExecutionResult 的 Python 可调用对象。生产图用 DeliveryHandlers.bindings() 将具体节点 ID 注册到方法，工作包执行通过 HarnessNodeHandler 对接 Harness。run-state.json 提供 node_states、attempts、active_node 和 generation。终态重开须显式使用 reset-node --reopen；被替换运行保持终止。

### 运行主线

[查看完整生产执行图（含状态转换、返工和恢复路径）](documentation/diagrams/graphflow-production-flow.svg)

```mermaid
flowchart TD
    P["发布快照"] --> B["创建或复用运行，生成计划与图"]
    B --> G["绑定 → 计划 → 计划门禁 → 架构影响与门禁"]
    G --> D["设计规格 → 设计门禁 → 重编图 → 实施入口"]
    D --> I["工作包实现"]
    I --> T["工作包测试"]
    T -->|实现缺陷，有剩余重试额度| I
    T -->|还有工作包| I
    T -->|全部完成| F["最终门禁在 Harness 核验全部规则"]
    F --> C["符合性检查 → 交付评审"]
    C --> Z["从验收快照打 ZIP 并核对哈希"]
    Z --> E["生成证据清单 → DONE → 下载"]
```

规格缺口转 AWAITING_SPEC_CHANGE；需核对的中断或评审转 AWAITING_HUMAN。人工批准技术任务会重新运行该节点。常规错误按额度重试，耗尽后转 ESCALATED。执行进程停止后，可再次对同一快照执行发布或对运行执行 execute。等待人工和规格修订时使用对应的 resume 命令。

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
通过本地环境注入的 `CLM_API_KEY`。

使用智谱 GLM 时，在启动执行器的环境中设置智谱密钥 `CLM_API_KEY`，并为角色绑定新的模型版本：

```powershell
python -B -m scripts.bootstrap_harness_profiles --model glm-5.4 --version 1.1.0
```

模型名以 `glm-` 开头时，执行器使用智谱 Chat Completions。默认请求地址为
`https://open.bigmodel.cn/api/paas/v4/chat/completions`，可用 `HARNESS_GLM_ENDPOINT` 指定完整接口地址。
其他模型沿用 Responses API 和 `HARNESS_MODEL_ENDPOINT`。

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

