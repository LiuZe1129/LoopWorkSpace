# 阶段五：统一发布、业务验收与本地交付

实现日期：2026-12-13。

新软件发布和报告发布使用统一 PublicationService，运行由阶段四 LifecycleEngine 与 worker 推进。工作流包提供业务输入适配、版本化验收实现和交付声明；核心负责受理幂等、恢复、有效证据校验、本地文件导出与回执提交。

软件继续交付可下载的本地构建 ZIP。报告交付 Markdown 文件，本阶段未增加远程部署或外部发送。

## 修改前后

| 项目 | 原行为 | 新生产行为 |
| --- | --- | --- |
| 发布 | 软件 SPEC 与报告创建各有入口 | PublicationSpec、PublicationService 与通用发布 CLI |
| 受理 | 缺少统一发布与运行创建协议 | PREPARED 完整记录落盘，再安装运行并返回 ACCEPTED |
| 幂等 | 软件路径有重复发布复用 | 工作流版本、输入、装配、权限与产物契约共同决定发布身份 |
| 调度 | 软件默认入口仍走兼容执行器 | 新发布固定 lifecycle.v1，worker 自动发现 |
| 验收 | 软件有门禁，报告仅整理资料 | 工作流包注册精确版本 completion_ref，报告增加验收节点 |
| 完成 | 节点完成及证据清单 | 有效业务验收、交付回执、证据清单全部满足后 DONE |
| 下载 | 固定识别 delivery.zip | 按交付 ID、文件类型和回执提供下载，核验哈希 |
| 展示 | 软件阶段及节点列表 | 新运行从工作流元数据读取阶段和节点归属 |
| 扩展 | 新任务需另接发布与下载 | 增加工作流包、契约及包注册项即可复用核心 |

## 全链路

```mermaid
flowchart TD
    U[用户需求与精确工作流版本] --> PKG[工作流包：输入适配和业务校验]
    PKG --> CHECK[编图、装配、权限及验收实现预检]
    CHECK --> P[持久化 PREPARED 发布记录]
    P --> INSTALL[安装运行、图修订、固定绑定和发布关联]
    INSTALL --> ACCEPT[ACCEPTED：已可靠受理]
    ACCEPT --> W[worker 发现待推进运行]
    W --> N[按依赖领取节点]
    N --> LOCAL[确定性处理器]
    N --> H[需要执行层的处理器委托 Harness]
    LOCAL --> RESULT[节点回执与产物快照]
    H --> RESULT
    RESULT --> S[统一状态提交与后续调度]
    S -->|重试、返工、等待| W
    S --> A[当前有效尝试全部完成，执行业务验收契约]
    A --> D[导出本地交付物并核对哈希]
    D --> R[持久化交付回执]
    R --> E[生成证据清单并固定清单哈希]
    E --> DONE[提交 DONE]
    DONE --> UI[看板展示验收结果与通用下载]
```

ACCEPTED 表示需求已进入可恢复的运行流程，DONE 表示验收和交付都已确认。持续自动推进需要 worker 进程在运行；实现本身不会替部署环境安装或启动系统服务。

## 发布协议

PublicationSpec 包含 WorkflowRef、输入、WorkflowAssembly、角色及产物契约，以及可选计划和业务规格引用。PublicationService 在受理前编图并校验，必须能解析精确版本的验收交付契约。

发布身份覆盖工作流 ID、版本和定义哈希、输入内容、配置引用及哈希、装配、角色权限、产物契约及业务规格引用。同一身份复用同一运行；输入修订或装配变化创建新运行。

.loop/publications/p-HASH.json 保存：

- 发布身份和运行 ID。
- 完整候选图、绑定、计划和初始状态。
- 候选数据哈希。
- PREPARED 或 ACCEPTED。

发布记录先写，运行安装后才返回 ACCEPTED。worker 在扫描运行之前先恢复 PREPARED 记录：

| 中断位置 | 恢复行为 |
| --- | --- |
| 准备记录落盘前 | 未受理，无运行；调用方可重试 |
| 准备记录已落盘，尚未安装 | worker 安装记录中的运行 |
| 安装目录或状态后，图指针尚未提交 | 根据同一候选恢复安装 |
| 图已提交，ACCEPTED 尚未写回 | 核对运行归属并补齐受理状态 |
| 重复投递或两个发布者竞争 | 发布记录锁与运行锁保护，复用同一运行 |

已经受理或已经执行过的运行若丢失活动修订，会报告需要对账；不会重新安装初始状态或重复执行。Windows 并发首次创建锁文件的初始化竞态也已修复，并验证无遗留文件句柄。

安装标记用于防止覆盖不属于该发布的运行。已开始执行或已完成的运行不会被重复发布重置。运行状态和 publication_accepted 事件都关联 publication_id。

## 验收和交付契约

WorkflowDefinition 新增可选 completion_ref 与 metadata。新生产定义使用 2.0.0，原 1.0.0 定义及兼容运行保留。

WorkflowRegistry 独立注册验收实现，恢复时缺少原版本会拒绝加载。验收实现接收 CompletionContext，只通过当前有效成功尝试的回执读取产物快照。

统一结果声明：

- checks：验收项 ID、是否通过、证据生产节点。
- deliverables：交付 ID、生产节点、回执中的产物索引、文件名与媒体类型。

核心补充验证器引用、节点尝试、输入哈希、图修订、绑定哈希和运行代次。验收项必须非空、唯一且全部通过；交付物必须来自成功回执中的产物快照。

软件包核对当前 SPEC 验收命令、符合性结论、交付审核和 ZIP 哈希。报告包核对来源内容、必要章节和非空内容，验收失败通过声明的 rework_target 返工报告节点。报告是确定性资料整理示例，不代表已实现模型驱动的研究报告生产。

交付文件从快照导出至运行内的 deliveries/身份目录。完整回执保存至 completions/HASH.json，再原子切换 delivery-receipt.json。重复恢复沿用同一身份和回执；旧代次的回执不能证明新代次交付。

证据清单包含活动交付回执、交付物、图修订、状态命令及节点尝试文件。DONE 提交前固定清单哈希；下载检查清单、当前有效回执、有效产物快照及交付文件。缺失、过期或被修改的证据均会阻止下载。再次执行 DONE 运行时若校验失败，返回 INVALID_EVIDENCE，保留原历史终态供审计。

## CLI

报告发布请求 request.json：

```json
{
  "workflow": {"workflow_id": "local-report", "version": "2.0.0"},
  "sources": ["materials/source.txt"]
}
```

发布并交由 worker 推进：

```powershell
python -m scheduler.publication_cli --root . publish request.json
python -m scheduler.worker --root . --interval 1
```

也可在发布命令中立即推进：

```powershell
python -m scheduler.publication_cli --root . publish request.json --execute
python -m scheduler.publication_cli --root . status RUN_ID
```

--execute 会推进当前可执行工作；后续定时重试、等待解除和进程重启仍由 worker 继续处理。返回码为 0（ACCEPTED 或 DONE）、2（推进中或等待）、1（错误或失败）。

软件原入口保持用法：

```powershell
python -m scheduler.main --root . publish-spec specs/project/drafts/change-spec.json
```

首次新发布使用 software-delivery 2.0.0、固定 Profile、统一受理记录及生命周期引擎。旧 publish-HASH 运行已经存在时，原入口复用兼容运行，不自动改绑。显式 --publish-only 仍只生成规格快照，不代表任务已入队。

通用 CLI 也可选择软件输入适配器：

```powershell
python -m scheduler.publication_cli --root . publish software-request.json --package scheduler.workflows.software.publication:prepare
```

software-request.json 声明 software-delivery 2.0.0 和已发布 snapshot 路径。软件真实执行需要现有模型、Profile 和沙箱配置。

## 扩展第三种工作流

工作流包提供定义、图提供者、处理器、角色、输入适配 prepare 与恢复装配 restore、验收交付实现、展示元数据。在 scheduler/workflows/__init__.py 的 RESTORE_PACKAGES 增加恢复注册项；发布时用 --package 选择输入适配器。

通用编译、调度、发布、验收协议和下载核心无需增加业务分支。专项测试用第三种单节点文本交付工作流验证了这条路径。

## 验收记录

全量回归：309 项通过、2 项跳过。收尾阶段五专项：23 项通过；覆盖并发受理、发布中断、第三种工作流、报告返工、交付前中断、证据缺失/篡改、代次失效、多交付物、旧执行入口加载新运行及 Windows 首次加锁竞争。软件正常交付和返工后的 ZIP 下载也已通过。

Harness 发布门禁、中文注释检查、前端脚本语法检查及改动空白检查通过。以上使用离线可控传输；不等同于真实模型或远程沙箱环境验证。

## 兼容及范围

- 旧运行、旧定义和旧软件执行分支保留，未自动迁移历史数据。
- scheduler.workflow_cli 的 report-create 保留为旧版本直接创建入口；新生产发布使用 publication_cli。
- 新运行的 execute 入口按原绑定加载；不能通过命令参数替换固定重试策略。
- 旧 reset-node 不能绕过新生产运行的生命周期控制，显式重开使用 runtime_cli。
- SPEC 版本变化创建新发布/新运行；在途规格迁移未加入。
- 本阶段交付协议实现本地文件导出。远程部署、外部发送和相关副作用对账需要后续对应适配器，不在本次实现中。
- 软件端到端验证使用可控模型和沙箱传输；真实模型和远程沙箱未在本次离线测试中验收。
