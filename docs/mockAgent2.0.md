# MockAgent 2.0：一个任务的完整执行流程

本文以“核对两份合成文档的标题是否完整”为例，从用户创建任务开始，追踪目标、工作、事实、资产和候选发现项如何产生，直到任务结算并释放运行名额。

**正常结束时，两份文档都核对完毕，其中一份标题为空。** 任务显示 `completed`，探索和目标仍为 `open`，空标题对应的候选项仍待人工复核。这三种状态分别回答批次是否执行完、业务目标是否达成、候选项是否经过验证。

本文描述显式注入业务 Mock 的本地联调场景。任务管理、Engine、业务服务和 PostgreSQL 事务使用项目实际实现。文档内容及核对规则预先给定，域名和快照地址仅用作合成数据标识。默认启动服务不会自动装载这组测试组件。

## 一、先看完整调用链

~~~text
用户创建任务
  └─ TaskService.create → TaskRepository.create
      ├─ ExplorationService.initialize_in → 探索、起始事实和约束
      └─ 任务、授权范围和创建审计 → 提交为 created

用户启动任务
  └─ TaskService.control → 检查状态、授权、预算和唯一运行名额
      └─ TaskManager.register → runtime_factory
          ├─ agent_factory → Goals、Planner、Worker
          └─ TaskRuntime → EngineControl → Engine.start
              └─ EngineRuntime → 运行线程、事件循环、Planner 和 Worker 协程

启动事务提交 → 同步剩余预算 → 开放 gate → 投递 start
  └─ Planner 协程
      ├─ Goals.goals → 提交开放目标
      ├─ Planner.plan → 提交两条 Intent 和两条 spawns 边
      └─ 发布工作编号 → 等待本批次的工作全部确认
          ├─ Worker 协程 1 → 核对 A → 资产、事实、锚点 → 提交 → 回执
          └─ Worker 协程 2 → 核对 B → 资产、事实、锚点、候选、证据 → 提交 → 回执

Engine 汇总回执 → 结束协程并等待清理 → EngineResult → 运行线程退出
  └─ TaskManager 观察线程 → TaskService._reconcile → _finish
      ├─ 提交任务终态、运行终态和生命周期审计
      └─ 释放 EngineRuntime 和 TaskRuntime → 下一任务可以启动
~~~

图中用两个 Worker 协程展示一种可能的分工。实际由空闲协程取得工作，完成顺序不固定。用户会话通过独立的 MockMainAgent 查询各阶段的业务数据，详见第八节。

## 二、应用启动与任务创建

### 1. 哪些对象会一直存在

[Server 启动应用](../pentora/server/app.py)时创建数据库连接工厂、探索图服务、发现项服务、任务仓储和任务服务。[引擎装配函数](../pentora/server/engine.py)创建资产服务、全局 Engine 和 TaskManager。后续任务复用这些公共对象。

此时应用还没有活动任务。测试夹具提供 Agent 工厂，等到具体任务启动时才创建三个执行组件。MockMainAgent 则由本地测试调用方独立创建。

### 2. 用户提交任务

假设用户通过 `POST /api/tasks` 提交以下内容。

| 参数 | 示例 |
|---|---|
| 任务名称 | 合成文档核对 |
| 任务目标 | 核对两份文档的标题是否完整 |
| 授权范围 | 精确子域名 docs.example.org |
| 超时时间 | 3600 秒 |
| 覆盖统计 | 开启 |

[任务路由](../pentora/server/tasks.py)将请求解析为 TaskCreateRequest，交给 [TaskService](../pentora/tasks/service.py) 检查范围格式等参数。[TaskRepository](../pentora/tasks/repository.py) 在创建事务内校验用户指定的模型配置、公司和分类引用，再调用探索服务初始化探索。

创建事务一次提交以下记录。任一步失败，整次创建回滚。

| 表 | 本次保存的内容 |
|---|---|
| explorations | 任务目标、描述和开放的探索 |
| exploration_nodes | 一条来源为 system、状态为 origin 的起始事实 |
| task_constraints | 用户提交的执行约束，如有 |
| tasks | 任务基本信息、探索编号和初始状态 created |
| task_scope | 操作员明确提交的授权范围 |
| activity | 创建任务的生命周期审计 |

用户填写的 `Task.goal` 是原始要求。起始事实把这份输入保留在探索图中。稍后由 Goals 创建的 Goal 节点才有独立的业务状态。此时还没有 Agent 工作，也没有运行记录。

下文使用一组示例编号说明关联关系。数据库实际分配的编号可能不同。

| 标识 | 示例值 | 用途 |
|---|---:|---|
| task_id | 1 | 在任务服务中定位这项任务 |
| exploration_id | 100 | 确定节点、边和活动属于哪张探索图 |
| 起始事实 ID | 1001 | 找回用户最初提交的任务内容 |
| run_id | 5001 | 启动时分配，区分同一任务的不同运行 |

## 三、用户启动任务

### 1. 准入和运行配置

用户调用 `POST /api/tasks/1/start`。任务服务通过 TaskManager 串行处理控制请求，检查任务是否存在、状态是否允许启动、唯一运行名额是否空闲。已暂停的活动任务仍保留名额。

任务服务读取获批范围、执行约束、模型配置引用和剩余时间，组装 RuntimeConfig，再预留运行号。本例的初始预算为 3600 秒。模型配置仅用于现有配置检查，合成场景不发起模型调用。

### 2. 创建本次运行的对象

TaskManager 调用 Server 提供的 runtime_factory。它先通过 agent_factory 构造本次运行的三个组件，再创建 EngineControl 和 TaskRuntime。

| 对象 | 持有的状态及责任 |
|---|---|
| TaskManager.active_runtime | 指向 TaskRuntime，表示谁占用当前应用的唯一运行名额 |
| TaskRuntime | 保存任务号、探索号、运行号、配置、时钟、控制器与观察信息 |
| EngineControl | 将任务控制操作转交给全局 Engine，携带运行号、执行组件和授权复核回调 |
| Engine.active_runtime | 指向本次 EngineRuntime，保存事件循环、队列、活动工作、计时器和结果 |
| Components | 持有一个 Goals、一个 Planner 和一个由所有 Worker 协程共享的 Worker 实例 |

TaskRuntime 和 EngineRuntime 以相同的任务号和运行号对应。前者负责协调任务生命周期，后者管理实际执行。新运行重新创建组件和工作映射。

### 3. 为什么启动线程后还需要等待

TaskManager 启动观察线程。EngineControl 以延迟执行方式启动 [Engine](../pentora/engine/engine.py)。[EngineRuntime](../pentora/engine/runtime.py) 在线程内建立 asyncio 事件循环，启动一个 Planner 协程和配置数量的 Worker 协程。此时工作准入开关 gate 仍然关闭。

任务服务重新锁定任务，检查状态、运行归属、授权和配置。启动事务把任务更新为 running，设置首次运行时间和截止时间，创建 running 状态的 agent_runs 记录，并写入 start 活动。

提交确认后才同步剩余时间。Engine 扣除跨线程传递消耗的时间，首次激活时投递 start 事件并开放 gate。启动事务回滚时，不应出现模拟目标或工作。控制接口返回 running 只表示启动成功。

## 四、Goals 和 Planner 如何生成工作

### 1. 初始化目标

Planner 协程收到 start，通过授权检查后调用 [Goals.goals](../pentora/engine/tests/mocks/documents.py#L70-L103)。Goals 在当前运行的业务事务中保存一个开放目标“模拟文档核对”，取得节点号 1002。

事务提交后，Goals 保存一份不可变的 GoalRef，包含任务号 1、运行号 5001、探索号 100、节点号 1002 和目标文本。调用返回目标文本元组，Planner 从已提交的引用取得准确的节点号。即使有人新增同名目标，工作也不会关联到错误节点。

普通暂停、恢复或唤醒沿用已有目标。当前合成场景的起始事实与 Goal 同属一个探索，二者之间没有自动添加的边。

### 2. 发布一个批次

[Planner.plan](../pentora/engine/tests/mocks/documents.py#L105-L133) 收到事件和目标文本，核对运行号、事件顺序和目标引用。默认场景预置两份文档。

| 文档 | 内容 | 对应工作 |
|---|---|---|
| sample-a | `title=示例甲` | Intent 1003 |
| sample-b | `title=` | Intent 1004 |

Planner 在一个事务中创建两个 open 状态的 Intent，并从 Goal 1002 向每个 Intent 建立一条 spawns 边。第二条边保存失败时，两条工作和计划内的边一起回滚，先前提交的 Goal 保留。

提交成功后，Planner 发布只读工作映射。映射以 Intent 主键为键，值是不可变的文档名称、内容及目标编号。Engine 只接收工作编号，无需了解标题核对规则。

| Planner 返回值 | Engine 后续行为 |
|---|---|
| None | 进入等待，收到有效 wake 后再次调用 Planner |
| 空元组 | 明确本批没有工作，进入收尾 |
| 非空编号元组 | 检查各项是互不重复的正整数，再放入 jobs 队列 |

只有明确等待唤醒时才能接受 wake。多个通知可以合并，已接受的通知也可能因紧接着停止而未被消费。计划发布后，Planner 协程等待本批次完成，不再自主产生下一批。

## 五、两个 Worker 如何并发核对文档

空闲 Worker 协程从 jobs 队列取号。每项开始前，Engine 用短暂的串行检查复核授权、任务状态和运行归属。通过后，在 active_work 中为当前编号登记一个 WorkExecution，保存协程句柄、开始时间、取消原因和结果。

**两个协程可以同时调用同一个 Worker 实例。** 工作映射只读，每次调用分别保存文档、核对结果、事务连接和业务编号。核对可以并发，同一任务的写回事务会因任务行锁而串行。数据库中同时可见的 running 节点数量不能代表实际并发数。

### 1. 每份文档共同经历的步骤

[Worker](../pentora/engine/tests/mocks/documents.py#L154-L185) 根据工作编号取得文档并检查标题。同步写入在后台线程完成。每份文档独立使用一次 TaskService.run_transaction。

1. 锁定任务，确认仍在运行、run_id 匹配，原批准范围及约束仍有效。该夹具还要求明确批准示例子域名。
2. 调用探索服务将当前 Intent 从 open 更新为 running。
3. 通过 [AssetService.ingest](../pentora/graphs/asset/service.py) 登记或复用子域名资产 2001。资产服务维护 assets.task_ids 与 task_asset_links。关联资产不会增加任务授权。
4. 通过 [ExplorationService](../pentora/graphs/exploration/service.py) 保存核对事实，建立 Intent 指向事实的 yields 边，再将事实锚定到资产 2001。
5. 根据样本是否缺失标题，决定是否创建候选项及合成证据。
6. 把结果引用写回 Intent，将其更新为 done。成功提交后，向 Engine 返回工作编号、核对记录数 1 和来源 mock。

running 和 done 位于同一份文档的事务中，外部查询可能只看到 open 和 done。

### 2. 文档 A 有标题

工作 1003 产生事实 1005，记录标题存在。Intent 保存 fact_id 和 asset_id。这份文档不创建发现项或证据。

### 3. 文档 B 标题为空

工作 1004 产生事实 1006，记录标题为空。空标题是本次核对的正常业务结果，Worker 继续完成以下操作。

- 调用 [FindingService.create](../pentora/findings/service.py) 创建合成候选项 3001，状态为 unconfirmed、验证状态为 unverified。服务同步创建 candidate 状态的探索节点 1007，关联资产并追加活动。
- 从候选节点 1007 向事实 1006 建立 derived_from 边，说明候选项依据哪条事实产生。
- 通过 import_evidence 登记合成快照和任务归属。快照包含固定时间、标签、摘要与长度，没有真实网络流量。
- 通过 bind_evidence 检查任务归属，保存绑定并记录对应活动。
- 在 Intent 中额外保存 finding_id、snapshot_id 和 binding_id，随后完成提交。

查询时要区分 findings 表的业务编号 3001 和探索图节点编号 1007。两者通过 findings.node_id 关联。事实的 confirmed 只表示已核对合成输入，候选项仍未经过人工验证。

## 六、如何从双图追溯一份结果

下图的实线展示探索图内部的业务边，虚线表示归属、资产锚点或跨表引用。编号仅为示例。

```mermaid
flowchart TD
    T["Task 1"] -.-> E["Exploration 100"]
    E -.-> O["起始事实 1001 · origin"]
    E -.-> G["Goal 1002 · open"]
    G -->|spawns| A["Intent 1003 · done"]
    G -->|spawns| B["Intent 1004 · done"]
    A -->|yields| FA["Fact 1005 · 标题存在"]
    B -->|yields| FB["Fact 1006 · 标题为空"]
    FN["Finding 节点 1007 · candidate"] -->|derived_from| FB
    FA -.->|锚点| AS["Asset 2001"]
    FB -.->|锚点| AS
    FN -.->|锚点| AS
    T -.->|任务资产关联| AS
    F["发现项 3001 · unconfirmed"] -.->|node_id| FN
    F -.->|证据绑定| S["合成证据快照"]
    T -.->|任务证据关联| S
```

| 持久化记录 | 正常双文档场景的结果 |
|---|---|
| tasks、agent_runs、explorations | 一个任务、一次运行、一个探索 |
| exploration_nodes | 7 个节点，包括起始事实、目标、两个工作、两条核对事实及一个候选节点 |
| exploration_edges | 5 条边，包括两条 spawns、两条 yields 和一条 derived_from |
| exploration_anchors | 3 个锚点，两个事实及候选节点均引用同一主资产 |
| assets、task_asset_links | 本任务关联一个示例子域名主资产，全局记录可复用 |
| findings | 一条人工待复核的合成候选项 |
| traffic_evidence_snapshots、task_evidence_snapshots、finding_traffic_bindings | 一份快照、一条任务归属、一条发现项绑定 |
| activity | 创建、启动、结算等生命周期审计，以及候选创建与证据绑定活动 |

要追查文档 B，可先在任务的节点列表中找到 run_id 为 5001、document 为 sample-b 的 Intent。从载荷取得事实、资产和发现项编号，再用发现项的 node_id 对照图中的候选节点，最后检查快照是否同时属于当前任务并绑定到该发现项。不同任务可以共用资产，不能仅靠资产编号判断结果归属。

## 七、批次结束、任务结算与资源释放

### 1. 引擎确认回执

Worker 提交后返回 CheckResult。Engine 检查结果类型、工作编号、模拟来源和非负记录数，并复查当前运行是否已经结束。通过后才累计 completed 和 records，摘除活动工作并确认队列中的该项已经处理。

队列为空只表示工作都被取走。Planner 协程还要等所有工作正常确认，再次检查运行条件后才发起结束。正常双文档场景的 completed 和 records 都是 2，分别代表确认完成的工作数和核对记录数。

### 2. 引擎线程退出

EngineRuntime 关闭新工作入口，设置结束信号，取消仍在等待的循环并收集退出结果。事件循环完成清理后生成 EngineResult，运行线程退出。观察线程需要确认真实退出，不能仅凭收到停止请求判定资源已经释放。

### 3. 任务服务结算

[TaskManager 观察线程](../pentora/tasks/manager.py)调用 TaskService 的复核与收尾逻辑。[EngineControl](../pentora/server/engine.py) 读取运行结果，形成模拟统计摘要。任务服务重新核对任务状态和运行号，在同一个结算事务中更新任务、运行和生命周期审计。

| 结果位置 | 正常完成后的值 |
|---|---|
| 任务 API | completed |
| tasks.status、agent_runs.state | 均为 done，同时记录各自的完成时间 |
| activity 中的 result 活动 | metadata.execution 保存来源 mock、completed 2、records 2 和空错误信息 |
| 探索与 Goal | 均为 open |
| 两个 Intent | 均为 done |
| 候选发现项 | unconfirmed、unverified |

如遇提交确认丢失，观察线程通过新连接复核持久状态，避免重复结算。结算和清理完成后，Engine.active_runtime 与 TaskManager.active_runtime 均清空，下一任务可以启动。公共服务继续存在，之前写入的业务记录保留。

## 八、MainAgent 如何独立参与

[MockMainAgent](../pentora/engine/tests/mocks/main.py) 在调用方自己的事件循环中工作。它不加入三个执行组件，也不占用 Worker 配额。无须前端即可查询任务摘要、目标、工作状态、资产数量、候选状态以及生命周期动作。

| 方法 | 行为 |
|---|---|
| submit | 校验只读请求及可读任务集合，按任务登记占用，返回本轮凭据 |
| status | 查看空闲、已受理、读取中或取消中的状态 |
| wait | 等待实际回复。等待超时不会自动取消查询 |
| cancel | 按任务号和回合号取消。旧回合的请求不能中止新回合 |
| close | 拒收新请求并等待活动回合退出。清理超时会明确报告 |

例如，两个 Worker 正在核对时，用户可以查询工作 A。即使用户取消这轮查询，文档核对也会继续。如果在读取期间任务被停止，Main 会对照读取前后的任务状态和运行号，发现变化时返回 stale，避免展示混合结果。同步查询已经发出时，会话保留占用直到读取线程返回。

同一 MockMainAgent 实例中，每个任务同时只接受一个回合，不同分段也不能绕过占用。当前 Main 只读，启动、暂停、恢复和停止必须使用任务管理接口。

## 九、暂停、停止、超时与失败时会发生什么

| 场景 | 执行行为与数据结果 |
|---|---|
| 人工暂停 | 关闭新准入，等待正在规划或核对的调用到达暂停边界。确认成功后保存 paused，保留运行号、组件和名额。若未及时确认，可能撤销暂停并复核状态 |
| 普通恢复 | 重查授权和配置，提交恢复状态，同步扣除暂停时间后的剩余预算，再开放 gate。若 Planner 原本在等待 wake，恢复本身不会生成该通知 |
| 服务中断后恢复 | 任务模块识别中断状态，显式恢复时使用新运行号和新组件。旧内存队列不会自动重放 |
| 主动停止 | 请求取消并等待清理。停止成功时任务表为 done、运行表为 stopped，逻辑任务状态为 stopped。若自然完成先发生，按实际结果结算 |
| 预算耗尽 | 引擎按任务服务传入的预算触发超时。正常超时结算后任务表为 timeout、运行表为 stopped |
| 授权撤销或无法确认 | 已撤销时停止放行。准入校验发生异常时按失败处理。已有资产关联不能代替授权 |
| 工作执行异常 | 失败上报给 Engine，取消剩余执行并收尾。未提交的数据回滚，先前已提交的数据保留 |

### 两个容易混淆的停止时机

**文档 B 已绑定证据，但事务尚未提交。** 如果此时发生异常或在提交前观察到取消，B 的事实、候选、快照、绑定和相关活动一起回滚。B 的 Intent 由先前的计划事务创建，仍为 open。A 已经提交的结果不会丢失。

**文档 B 已经提交，但 Engine 还没有收到回执。** 此时停止可留下两个 done 的 Intent，但 Engine 只确认了一份工作。业务记录与引擎计数分别反映提交和确认，二者之间存在时间窗口。这一场景由[提交后停止测试](../pentora/engine/tests/test_mock_v2.py#L114-L153)直接验证。

## 十、当前能力边界与延伸阅读

当前流程可以验证从创建任务到释放运行名额的单批次业务闭环。它只处理预定义的本地合成文档，不会根据事实自主规划下一批工作，不自动判断目标达成，也不代替人工复核。

- [PENTORA Agent 详细架构设计](../pentora/agent/docs/architecture/PENTORA%20Agent%20详细架构设计.md)
- [PENTORA MockAgent 2.0 实现与验收报告](../pentora/agent/docs/mock/PENTORA%20MockAgent%202.0%20实现与验收报告.md)
- [PENTORA 模拟执行现状与联合调用链](PENTORA模拟执行现状与联合调用链.md)
- [数据库表与字段说明](数据库表.md)
