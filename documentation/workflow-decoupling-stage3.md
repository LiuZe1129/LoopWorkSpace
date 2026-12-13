# 阶段三：工作流定义、装配与软件图解耦

实现日期：2026-12-12。

阶段三已建立通用编译和运行入口，软件图与报告图共用节点分派、尝试记录和回执协议。WorkflowDefinition 不持有处理器实例；它声明依赖，由 WorkflowAssembly 和独立注册表解析。默认软件发布 CLI 保留兼容路径，通用发布服务仍属阶段五。

## 改动前后

| 内容 | 阶段二 | 阶段三 |
| --- | --- | --- |
| 编图 | 软件固定主干 | 通用入口调用工作流自己的静态图或编图器 |
| 处理器引用 | 软件图声明 HandlerRef | 任意图支持直接 HandlerRef 或 handler_slot，二者互斥 |
| 绑定 | 按软件环境装配 | WorkflowAssembly 显式绑定精确版本与配置哈希 |
| 校验 | 软件必须节点与结构检查混合 | 通用结构检查与软件业务校验分离 |
| 数据交接 | 输入引用与尝试快照 | 增加具名输入、上游输出契约和生产尝试引用 |
| 输入 | 主要绑定软件 SPEC | 通用输入；软件 SPEC 由软件包解释 |
| 图更新 | 计划和图分别写入 | 计划、图、绑定快照成组提交，活动指针统一切换 |
| 完成 | 软件终结路径 | 必要节点及声明终结节点完成后生成证据、进入 DONE |
| 扩展示例 | 软件生产图 | 双入口汇合的本地资料报告图 |

## 代码入口

- `scheduler/workflow.py`：定义、装配、注册表、编译校验、绑定快照、修订存储、创建与恢复入口。
- `scheduler/workflows/software/compiler.py`：软件主干、编图与业务校验；`scheduler/drg.py` 保留兼容导出。
- `scheduler/workflows/software/workflow.py`：软件图提供者与通用软件运行创建入口。
- `scheduler/workflows/report.py`：资料收集、资料统计、报告组合三个确定性处理器及非软件图。
- `scheduler/workflow_cli.py`：本地报告创建、执行与重新加载入口。
- `scheduler/executor.py`：读取活动修订、解析回执数据输入、向节点传递固定配置。
- `tests/test_workflow_stage3.py`：阶段三专项验收。

## 运行时序

```mermaid
flowchart TD
    I[输入与 WorkflowRef] --> P[静态图提供者或版本化编图器]
    P --> G[候选图：节点、边、输入输出与终结节点]
    A[WorkflowAssembly] --> R[解析 HandlerRef 或 handler_slot]
    G --> R
    H[独立 HandlerRegistry 与配置注册表] --> R
    R --> V[结构、业务、契约与权限预检]
    V --> B[固定定义、输入、配置、角色与处理器]
    B --> C[写入完整 GraphRevision]
    C --> PTR[原子切换 active-revision.json]
    PTR --> D[调度器读取一致修订]
    D --> N[创建 NodeAttempt 与输入快照]
    N --> LOCAL[确定性处理器]
    N --> ADAPTER[需要执行层的处理器]
    ADAPTER --> HARNESS[Harness Task 与 Execution]
    HARNESS --> RECEIPT[保存回执与产物快照]
    LOCAL --> RECEIPT
    RECEIPT --> COMMIT[提交节点成功状态]
    COMMIT --> NEXT{必要节点全部完成?}
    NEXT -->|否| D
    NEXT -->|是| E[校验终结节点并生成证据]
    E --> DONE[DONE]
```

图支持多个入口和汇合依赖，目前执行器逐个调度就绪节点，图上的并行分支不代表并发执行。报告示例为：

```mermaid
flowchart LR
    S[资料收集 sources] --> R[报告组合 report]
    A[资料统计 analysis] --> R
```

报告节点声明两个具名输入，从生产节点已提交回执解析并校验产物快照，再把生产尝试与输入引用加入上下文。此示例用于证明编排与软件领域解耦，处理器执行确定性整理和统计，没有模型报告审核功能。

## 固定与追溯

绑定快照保存工作流定义及哈希、装配及哈希、提供者版本、实际编译输入及哈希、节点 HandlerRef、配置内容、角色权限和产物契约。新软件入口要求固定 Profile 引用并在创建前加载校验；节点执行不再读取可变的默认 Profile。软件 TaskBuilder 当前随软件工作流代码版本发布，尚无独立可替换的 TaskBuilder 注册接口。

NodeAttempt 记录绑定快照哈希和图内容哈希，原有 Harness Execution、TaskResult、输入与产物快照关联继续保留。历史修订包含各版绑定快照。

load_workflow_executor 按固定定义、处理器版本及配置校验后重建权限；缺失版本或配置不符会拒绝加载。版本引用不保存 Python 源码，部署仍需保留对应实现。

## 图修订与中断处理

一个修订文件同时包含可选计划、图、完整绑定快照、父修订和内容哈希。active-revision.json 是唯一提交点。

1. 候选写入或指针切换失败，上一修订仍有效。
2. 指针提交后镜像未更新，下次加载按活动修订重建计划、图镜像。
3. 父修订不匹配，拒绝陈旧提交。
4. 编图提交与节点执行共享运行锁，编图处理器允许在同线程重入。
5. 活动或已完成节点的声明和上游依赖不能原地改变。
6. 既有节点的处理器和配置键不能静默更换；新节点仅使用固定装配中已有或声明的处理器及已绑定配置。
7. 工作流、装配、角色与配置不能在当前运行中升级；新版本创建新运行。显式迁移和失效传播留待阶段四。

根目录 execution-graph.json、execution-plan.json 是兼容视图，不能通过直接编辑它们修改新运行。旧运行不在读取时自动升级为新绑定。

## 使用

仓库目录执行，源文件路径相对于 root：

```powershell
python -m scheduler.workflow_cli --root . report-create report-demo materials/source.txt
python -m scheduler.workflow_cli --root . report-run report-demo
```

创建命令读取并固定资料，然后执行报告图；第二条按已保存配置重新加载。DONE 运行不重复执行成功节点。报告路径可从 .loop/runs/report-demo/run-state.json 的 artifact_refs 获取。

程序接口为 create_workflow_run、load_workflow_executor 和软件适配 create_software_run；软件生产模式要求 Harness 处理器与固定 Profile。原 scheduler.main publish-spec 保留软件兼容行为，尚未切换通用发布协议。

## 验收与边界

验证结果：阶段三专项 26 项通过；全量回归 266 项通过、2 项跳过；Harness 发布门禁与中文注释检查通过。

专项测试覆盖两种图共用编译/执行入口、错误绑定拒绝、数据契约与结构、固定配置恢复、缺失版本、升级隔离、修订中断、陈旧提交、已完成节点保护、运行锁、软件重编译及固定 Profile 的 ZIP 交付。

软件交付测试使用可控模型和沙箱传输，实际经过 Harness 契约与 ZIP 内容校验，不代表真实模型或远程沙箱环境已验收。

当前支持 DAG 和 all_required 完成策略。未新增多 Task 节点、并发执行、通用后台恢复、通用返工策略或通用发布幂等。执行器仍保留软件规格变更与返工分支，阶段四继续解除其业务耦合。当前结论是图定义与正常编排路径已通用化，五层改造尚未全部完成。
