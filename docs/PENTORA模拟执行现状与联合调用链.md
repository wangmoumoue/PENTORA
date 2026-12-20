# PENTORA 模拟执行现状与联合调用链

2026-12-20 · 当前本地工作树 · PostgreSQL 版本 16.2 · 项目数据库结构版本 33

**注入 Mock Agent 后，PENTORA 已经能走完一次单批次任务的运行生命周期。** 从创建任务、检查授权、启动运行、分配工作、并发核对，到结果持久化和释放运行名额，使用的都是项目现有代码。默认启动应用不会自动注入这组 Agent。

**显式注入文档场景后，同一任务可以自动留下完整的业务记录。** [document_scenario](../pentora/engine/tests/mocks/documents.py) 固定核对两份合成文档。一次正常运行会保存一个开放目标、两条已完成工作、两条核对事实、一条候选发现项及其合成证据。加上任务创建时的起始事实，共七个节点。两个文档引用同一个子域名资产。批次成功时，探索和目标仍为 open，候选项仍待复核。

第一节说明各模块内部如何执行，第二节给出联合调用和结果追溯方法，第三节保留旧场景的对照数据。本轮实测见[业务级 Mock 联调与验收报告](PENTORA业务级Mock联调与验收报告.md)。

## 一、各模块内部如何执行

### 1. 应用装配与数据库

源码入口为 [server/app.py](../pentora/server/app.py#L37)、[server/engine.py](../pentora/server/engine.py#L76) 和 [database.py](../pentora/database.py)。

FastAPI 的应用生命周期负责创建数据库连接工厂、探索图服务、发现项服务、任务仓储、资产图服务、Engine 和 TaskManager。不同任务复用同一应用内的公共服务。每次登记运行时，任务管理器调用 runtime_factory，为当前批次构造 TaskRuntime 和 EngineControl。此时才决定本次是否注入组件。

| 使用方式 | 实际执行对象 | 适合观察什么 |
|---|---|---|
| 默认调用 create_app，不传 agent_factory | 真实任务服务、Engine、Planner 和 Worker 循环，运行中没有 Agent 组件 | 验证启动、暂停、恢复、停止、超时、关闭。无时限时可一直等待并占用名额 |
| 测试通过 agent_factory 注入 Components | 真实公共服务和运行循环，三个 Agent 使用测试替身 | 验证预设目标、单批工作、并发、取消、异常和自然完成 |
| 测试注入 document_scenario | 同一套运行循环，通过共享的任务、双图和发现项服务落库 | 按任务和运行号追溯文档、事实、资产、候选项和证据 |
| 旧测试显式选择 simulated_executor | 任务层使用 MockExecutor，跳过 EngineControl 和引擎循环 | 人工触发完成、失败及执行器内部故障，单独验证任务层 |

联调测试使用真实 PostgreSQL。任务、运行、节点、资产、发现项和活动都按现有事务写入。测试数据可以是合成的，数据库的外键、状态约束、提交和回滚仍然生效。应用中没有一个全局开关会给所有人工写入的业务记录自动添加模拟标签。

### 2. 任务管理

源码入口为 [TaskService](../pentora/tasks/service.py)、[TaskManager](../pentora/tasks/manager.py)、[TaskRuntime](../pentora/tasks/runtime.py#L130) 和 [TaskRepository](../pentora/tasks/repository.py)。

任务模块回答三个问题：当前任务能否开始，运行中的控制命令有没有生效，任务最终应记录为什么状态。

- **创建。** TaskService 校验范围格式。TaskRepository 在创建事务里初始化探索、起始事实和约束，登记任务与范围，服务同时写入创建活动。创建成功时允许没有已批准范围，启动时会再次检查。
- **准入。** TaskManager 只保留一个活动任务。开始前读取目标、模型配置引用、批准范围、约束和剩余预算。即便执行的是模拟工作，正常任务入口仍要求有效授权。
- **运行。** TaskRuntime 记录任务号、探索号、批次号、运行配置、控制器、线程及待处理操作。任务层负责预算和最终状态，EngineControl 将任务层指令转成对应运行号的引擎调用。
- **结算。** 观察线程核对持久化批次和真实线程状态。服务在同一结算事务中更新任务、运行记录和任务生命周期活动。成功提交后释放名额，结算失败时可复核已有结果。

[旧 MockExecutor](../pentora/tasks/runtime.py#L34) 自己启动等待线程，可以通过 finish 人工指定结果。它不会分发文档，也不会产生真实的 Planner 或 Worker 调用。使用这类测试时，验证范围只到任务管理与执行器协议。

### 3. 授权管理与人工审批

源码入口为 [governance/access.py](../pentora/governance/access.py#L88)、[任务范围读取](../pentora/tasks/repository.py#L99)、[人工审批接口](../pentora/server/target_approvals.py#L24) 和 [运行准入回调](../pentora/server/engine.py#L84)。

| 数据或动作 | 当前含义 |
|---|---|
| task_scope | 从任务范围中读取操作员批准且未标为自动扩展的规则 |
| company_scope | 按任务关联的公司或已批准的公司规则，读取相应公司已获操作员批准的范围 |
| task_asset_links、assets.task_ids | 表示资产与任务有关联，可用于清单、查询及历史追溯 |
| task_target_approvals | 记录任务资产的人工审批决定及原因。单独写该表不会新增 task_scope 规则 |
| 运行时 authorize | 核对运行号、任务运行状态、探索归属、原批准范围是否仍有效、约束是否一致 |

启动和恢复提交前会再检查配置。目标组件、规划组件及每项核对开始前，还会通过独立短连接复核。业务场景只接受运行配置中明确列出的 subdomain 规则 docs.example.org。Worker 接收的是 Intent 节点编号，没有根据某个 URL 发起实际访问。这里验证的是运行授权与任务配置仍然有效，不能据此推断已完成真实工具的逐次访问审批。

### 4. 资产图

源码入口为 [AssetService](../pentora/graphs/asset/service.py#L44)、[AssetStore](../pentora/graphs/asset/store.py) 和 [资产接口](../pentora/server/assets.py)。

测试或人工调用方提交合成资产时，服务执行真实的字段校验、归一化、去重、属性合并、任务关联、解除关联和删除保护。资产身份由各类资产的业务字段决定。同一次任务可以关联多条资产，同一条资产也能关联多个任务。

例如在任务运行期间人工登记一条根域名资产并填入 task_id，数据库会形成资产记录和任务关联。调用方随后可把某条事实锚定到该资产。资产关联表示这项记录与任务相关，事实锚点表示某条探索记录涉及该资产。

引擎联调工厂可以取得同一 AssetService。[现有联调夹具](../pentora/engine/tests/test_integration.py#L28) 会读取资产数量。文档场景调用 ingest 登记合成子域名并关联当前任务，同一资产可在多个任务间复用。基础 MockWorkerAgent 没有调用登记接口，工作计数增加时不会自动增加资产。已有事实锚点也无法单独证明检查已经完成。

### 5. 探索图

源码入口为 [ExplorationService](../pentora/graphs/exploration/service.py)、[ExplorationStore](../pentora/graphs/exploration/store.py) 和 [目标接口](../pentora/server/goals.py)。

探索图在任务创建时就有真实数据。任务仓储调用 initialize_in，传入创建事务的连接，写入探索、起始事实和约束。起始事实的类型为 fact，状态为 origin，内容包含任务目标和描述。创建事务失败时，这些记录与任务一起回滚。

当前有三种容易混淆的“目标”。

| 名称 | 来源 | 持久化位置 | 当前用途 |
|---|---|---|---|
| 任务目标 | 创建请求中的 goal | 任务、探索及起始事实载荷 | 描述本次任务要做什么 |
| Goal 节点 | 调用目标接口或相应探索图业务接口 | exploration_nodes | 记录可查询、可维护的目标及其状态 |
| MockGoalsAgent 返回的目标 | 测试替身固定返回“模拟文档核对” | 基础场景保存在内存，文档场景同时写入开放 Goal | 给模拟规划器提供输入 |

基础场景只使用临时工作编号。文档场景先提交 Goal，随后用它的编号关联两条 Intent。Planner 交给 Engine 的 work_id 就是 Intent 主键。Worker 在写回事务里依次将 open 更新为 running 和 done，外部读取通常只看到 open 和 done。这里的 running 是事务内的状态迁移，无法用于判断后台线程此刻是否活跃。人工维护节点、边、资产锚点、约束和活动时，仍要经过探索服务的归属校验、状态规则和终态保护。

### 6. 发现项、证据及复核

源码入口为 [FindingService](../pentora/findings/service.py)、[发现项接口](../pentora/server/findings.py) 和 [证据接口](../pentora/server/evidence.py)。

这一部分已经具备实际业务联动。用合成数据调用这些接口，可以验证以下路径。

1. **创建候选发现项。** FindingService.create 默认写入人工发现项，文档场景通过内部参数标明 mock 来源，初始业务状态为 unconfirmed，验证状态为 unverified。它在同一连接内调用探索服务，同步 candidate 节点并追加 finding_candidate 活动。
2. **导入证据。** 调用方提供合成请求与响应的元数据。接口保存快照并建立任务与快照的关系。提交 URL 字符串不会在此接口内触发网络请求。
3. **绑定证据。** 服务确认发现项属于当前任务，快照也已登记在该任务下，再写绑定记录并依据实际绑定生成探索活动。绑定与对应活动在同一事务完成。
4. **复核与复测。** 调用方可以提交决定、说明和复测记录。业务记录由接口保存，结果仍由调用方提供。

工作回执 CheckResult 保持精简。业务场景先保存具体结果，再返回编号、记录数和模拟来源。FindingService.import_evidence 统一处理 HTTP 导入和内部快照写入，写入时检查任务可写性。合成快照保存的是文档标识和内容的摘要、长度及固定样本元数据。没有抓取流量，也没有提交人工审批、验证或复测决定。

### 7. Engine 与三个 Mock Agent

源码入口为 [Engine](../pentora/engine/engine.py)、[EngineRuntime](../pentora/engine/runtime.py)、[组件协议](../pentora/engine/models.py) 和 [三个测试替身](../pentora/engine/tests/mocks/__init__.py)。

Engine 管理唯一活动 EngineRuntime。每个批次使用一个真实运行线程，线程内执行一个 asyncio 事件循环，包含一个 Planner 协程和配置数量的 Worker 协程。默认配置是两个 Worker，基础联调夹具配置三个，文档联调按用例配置一个或两个。多个执行位置可以复用同一个 Worker 实例。

| 组件 | 输入 | 模拟行为 | 返回结果或控制效果 |
|---|---|---|---|
| MockGoalsAgent | 无参数调用 goals | 返回固定目标，也可模拟初始化异常 | 一个目标文本元组 |
| MockPlannerAgent | EngineEvent 和目标元组 | 检查合成目标，按场景等待、失败或交出预先声明的编号 | None 表示等待，空元组表示无需工作，默认批次为 (1, 2) |
| MockWorkerAgent | 一个正整数 work_id | 构造两条合成记录，一条 ID 有效，另一条 ID 为空，统计有效记录。可受控阻塞、抛错或延迟取消 | 每项正常返回 CheckResult，records 为 1，source 为 mock |

因此使用默认批次时，两个工作编号各核对两条合成记录，每项统计一条有效记录。最终 completed 为 2，records 也为 2。两个数字相等是当前样本设计的结果。换成每项各返回三条有效记录，完成工作数仍为 2，记录数则为 6。

引擎自己负责工作编号校验、并发限制、控制等待、授权复核、计时、结果检查与资源释放。测试通过 Event 固定执行时序，可以让三个 Worker 同时停在核对步骤，观察第四项是否错误进入。实际核对的输入始终来自测试替身。

## 二、模块联合执行的完整调用链

### 1. 先装配应用，再创建运行

~~~text
create_app(settings, engine_config, agent_factory)
└── lifespan
    ├── Database.initialize
    ├── ExplorationService ── 供任务仓储、发现项服务及引擎共用
    ├── FindingService
    ├── TaskRepository
    ├── assemble_engine
    │   ├── AssetService ── 供资产 API 和引擎共用
    │   ├── Engine ── 当前还没有活动运行
    │   └── TaskManager(runtime_factory)
    ├── TaskService(repository, manager)
    └── recover ── 识别上一次遗留的任务，不自动续跑
~~~

应用级对象在服务启动时创建。传入 agent_factory 只是配置了如何构造模拟组件。实际调用它发生在注册新运行的过程中。任务 A 结束后，公共对象仍可服务任务 B；运行号、通知队列、工作句柄和线程重新建立。

### 2. 从一次创建请求到模拟工作放行

~~~text
POST /api/tasks
└── TaskService.create
    └── 创建事务
        ├── TaskRepository.create
        │   ├── ExplorationService.initialize_in → 探索、起始事实、约束
        │   ├── 保存任务 → 关联 exploration_id
        │   └── 保存操作员声明的范围
        └── 写入 create 活动
提交后返回 task_id，当前还没有运行批次

POST /api/tasks/{task_id}/start
└── TaskService.control → _control
    ├── 检查任务状态、名额、授权、配置和约束，预留 run_id
    ├── TaskManager.register → runtime_factory
    │   ├── agent_factory → Components（仅显式注入时）
    │   ├── 构造本批次 authorize 回调和 EngineControl
    │   └── TaskRuntime → 保存任务、探索及运行编号
    ├── TaskManager.observe → 启动结果观察线程
    ├── EngineControl.start → Engine.start(deferred=True)
    │   └── 建立 EngineRuntime → 启动真实线程和各异步循环，暂不放行
    ├── _commit → 重新锁定任务、复验授权和配置
    │   └── 写入 agent_runs、任务运行状态、start 活动并提交
    └── _sync_budget → EngineControl.sync_budget → Engine.activate
        └── 核对剩余时间，投递 start 事件，开放 gate
~~~

[启动服务代码](../pentora/tasks/service.py#L171) 分开处理线程准备和数据库提交。启动失败、提交回滚或提交确认丢失时，任务层通过新连接复核实际批次。取得运行号或创建了线程，都不足以说明模拟工作已经开始。启动请求返回的 running 也只说明启动阶段成功，最终结果要单独查询。

### 3. 从 start 事件到批次完成（基础场景）

~~~text
Planner 取得 start
├── 核对准入 → MockGoalsAgent.goals → 固定目标
├── 再次核对准入 → MockPlannerAgent.plan
│   ├── None → 等待本批次明确的 wake
│   ├── 空元组 → 无待处理工作
│   └── (1, 2) → 校验编号并放入 jobs
└── 等待 jobs.join
    ├── Worker A 取走 1 → 核对准入 → check(1) → 检查结果 → task_done
    └── Worker B 取走 2 → 核对准入 → check(2) → 检查结果 → task_done

全部工作确认 → Planner 复核结束条件 → finish("completed")
~~~

上图展示一种可能的分工，实际由空闲 Worker 领取，同一个 Worker 也可能先后完成两项。新工作进入前的短授权检查按顺序进行，核对阶段可以并发。队列被取空只说明编号都发出去了，jobs.join 还要等每项正常确认。

Planner 返回 None 时，当前运行才能接受 wake。已确定批次后再次 notify 会返回 false。当前不存在 Worker 产出事实后自动唤醒 Planner、继续产生下一批任务的流程。各个循环独立运行，规划决策仍限定为一个预设批次。

### 4. 文档场景如何自动写入双图和发现项

[联调夹具](../pentora/engine/tests/test_business.py) 通过原有四参数工厂接收 task_id、run_id、探索服务和资产服务。闭包从同一应用取得任务和发现项服务。装配时只构造组件，启动事务提交并经 Engine 放行后才写数据。

~~~text
Goals.goals → 保存 goal/open → 返回固定目标文本元组
Planner.plan → 可先等待 wake → 同一事务保存两个 intent/open 和两条 spawns 边
             → 提交后交付两个 Intent 主键
Worker.check → 取本批文档 → 核对 title 字段 → 每份文档独立事务
  ├── 复核任务、运行号、原范围和约束 → intent/running
  ├── AssetService.ingest → 关联子域名 → fact/confirmed + 资产锚点
  ├── intent ──yields──▶ fact
  ├── 仅标题为空的样本
  │   ├── FindingService.create → finding/candidate + 资产锚点 + 活动
  │   ├── finding ──derived_from──▶ fact
  │   └── import_evidence → bind_evidence → 绑定活动
  └── intent/done + 结果编号 → 提交成功 → CheckResult
Engine 汇总已确认工作 → TaskService 另行结算
~~~

**如何查一份文档。** 在任务的节点列表中按 run_id 和 document 找到 Intent。payload 中的 goal_id 指向目标，fact_id 指向核对事实，asset_id 可与事实锚点比对。sample-a 有标题，仅记录事实。sample-b 的标题为空，附带 finding_id、snapshot_id 和 binding_id。用 finding_id 查询发现项，其 node_id 才是图中的候选节点编号。快照 source_traffic_id 以 mock 开头，依次包含运行号、Intent 编号和样本名。不同任务可能共享资产编号，查询证据时仍须限定任务。

**失败时如何读数据。** 目标、整批计划、每份文档和最终结算分别提交。绑定失败时，该份文档的写入一起回滚，Intent 仍为 open。先前成功的文档保留。同步数据库线程在提交前检查取消信号，已提交的事实不能通过取消撤销。遇到提交与停止竞争时，应分别查看业务记录和引擎已确认的计数。

#### 基础场景仍可独立演示人工操作

~~~text
同一 task_id
├── 引擎自动路径
│   ├── 读取任务、运行号、范围与约束
│   └── 执行预设工作 → 累计结果
└── 测试或人工明确调用的业务路径
    ├── AssetService.register → 资产及任务关联
    ├── add_approval → 任务资产审批记录
    ├── ExplorationService.add_goal → Goal 节点
    ├── ExplorationService.create_node → Fact 节点及资产锚点
    ├── FindingService.create → 发现项、探索节点及活动
    ├── import_evidence → 证据快照及任务关联
    └── FindingService.bind_evidence → 绑定及探索活动
~~~

两条路径通过 task_id 和 exploration_id 关联。共享对象不会把独立请求合并成一个事务。举例来说，先登记资产，再创建发现项，后一步失败时已提交的资产仍保留。发现项自身与它对应的探索节点则在该次业务事务中同步。

需要在运行中演示这些操作时，可以让 MockWorkerAgent 等待释放信号，待调用方完成业务数据写入后，再让 Worker 返回。应在可写阶段完成节点、资产关联和发现项等受终态保护的变更。引擎不会为等待人工录入而自动延迟完成。

### 5. 最终结果由谁写入数据库

~~~text
EngineRuntime.finish
└── 关闭入口 → 取消剩余循环 → 等待资源退出 → 形成 EngineResult
    └── 引擎运行线程结束

TaskManager.observe
└── TaskService._reconcile → 核对 task_id、run_id、线程和持久状态
    └── _finish
        ├── EngineControl.status → 取得结果和模拟摘要
        ├── _commit → _save
        │   ├── tasks → 更新任务状态和时间
        │   ├── agent_runs → 更新本次运行状态及结束时间
        │   └── activity → 写入生命周期活动及模拟摘要
        └── 常规路径提交成功后释放引擎和任务运行引用
~~~

[EngineControl.status](../pentora/server/engine.py#L52) 将模拟统计整理为 metadata.execution。[任务结算](../pentora/tasks/service.py#L255) 负责最终状态转换。一个成功的模拟批次在任务 API 中显示 completed，数据库中任务和该运行批次通常都写为 done。手动停止的任务也可能在 tasks 表中显示 done，需要结合最近一次 agent_runs.state 识别逻辑状态。

| 查询入口 | 能核对什么 |
|---|---|
| GET /api/tasks/{task_id} | 当前任务状态、运行号、时间及配置 |
| GET /api/tasks/{task_id}/activity | 任务生命周期操作和模拟摘要。正常自然完成通常有 create、start、result |
| GET /api/tasks/{task_id}/timeline | 探索中的活动时间线，包括额外业务操作产生的活动 |
| GET /api/tasks/{task_id}/dashboard | 任务相关业务统计。要与模拟核对计数分别理解 |
| Engine.get_status(run_id) | 内部即时状态、活动工作数、是否等待组件或唤醒。运行引用释放后应查持久记录 |

### 6. 暂停、终止和故障时的联合行为

| 场景 | 当前处理方式 |
|---|---|
| 人工暂停与恢复 | 先关闭新工作入口，等待当前调用到达暂停边界。确认成功后保存暂停时间。恢复时复用同一批次并重新校验配置，提交后再放行 |
| 人工暂停等待超时 | 尝试撤销本次暂停，任务层根据持久化状态复核，不提前宣称已暂停 |
| 授权撤销或查询失败 | 确认撤销时直接停止。无法确认授权时关闭入口，空闲可冻结待复核，仍有活跃调用时按失败收尾 |
| 任务到期 | TaskRuntime 根据 UTC 锚点和单调时钟计算剩余量。引擎扣除交付时间，已经到期就不启动新工作 |
| Worker 异常或返回错误来源 | 失败收尾，取消其他循环。记录固定错误类别，不把异常正文作为模拟结果 |
| 主动停止与自然完成同时发生 | 核对真实线程结束结果。终态提交检查旧状态与运行号，避免重复成功结算 |
| 取消清理较慢 | 停止请求已受理时仍保留运行名额。等待真实退出不消耗数据库结算重试次数 |
| 删除与事务失败 | 活动任务先确认停止及关闭。删除事务回滚后可用缓存结果补做结算，删除请求需要重新发起 |
| 应用关闭和重新加载 | 正常关闭协调中断。重新加载识别遗留运行。显式恢复使用新运行号，不重放进程内工作队列 |

## 三、基础场景的两次历史对照运行

此前为编写文档单独执行了两次联调。使用独立的临时 PostgreSQL 集群、FastAPI TestClient、项目已有的 [application 联调夹具](../pentora/engine/tests/test_integration.py#L28) 和 [scenario 测试替身](../pentora/engine/tests/mocks/__init__.py#L76)。两次均通过 HTTP 创建和启动任务，使用三个 Worker 执行位置，实际工作编号为 1、2。Worker 进入等待后读取一次数据库，完成后再次读取。第二次另在释放 Worker 前记录人工操作结果。

| 核对项 | 任务 1，仅执行模拟批次 | 任务 2，运行期间补入业务数据 |
|---|---|---|
| 启动后、人工操作前 | 起始事实 1 条 | 起始事实 1 条 |
| 额外调用 | 无 | 登记资产、记录审批、添加目标、创建带锚点的事实、创建发现项、导入并绑定合成证据 |
| 结束时任务资产关联数 | 0 | 1 |
| 结束时探索节点 | fact/origin | fact/origin、goal/open、fact/confirmed、finding/candidate |
| 结束时发现项数 | 0 | 1 |
| 结束时任务关联的证据快照数 | 0 | 1 |
| 模拟核对结果 | 2 项完成，2 条有效记录 | 2 项完成，2 条有效记录 |
| 任务状态 | completed | completed |
| 两层活动运行引用 | 均已释放 | 均已释放 |

第二次调用中，证据 URL 仅作为合成元数据写入，未访问该地址。额外业务记录由测试调用方提交。两次直接从生命周期活动读取的 execution 内容相同。

~~~json
{
  "source": "mock",
  "completed": 2,
  "records": 2,
  "error": ""
}
~~~

**最能说明边界的是任务 2 的开放目标。** 业务接口成功保存了目标，任务完成后它仍是 open。当前 Planner 判定批次完成的依据是预设工作已经全部确认。它没有读取这个目标来决定能否结束，也没有把它更新为 met。类似地，候选发现项不会因为任务完成而自动变为已验证。

## 四、当前完整程度与阅读建议

| 想验证的事情 | 当前可以得出的结论 |
|---|---|
| 从创建、启动到执行、结算、释放是否能完整走通 | 可以。测试装配注入组件后，单批次能自然结束，默认服务不自动装载测试组件 |
| 各业务模块能否围绕同一任务联合演示 | 可以。调用方可以在同一任务中组织资产、审批、探索记录、发现项和合成证据 |
| 只提交任务目标，能否自动产生上述全部业务记录 | 默认应用不会。显式选择文档场景并满足授权后，预定义数据自动写入，人工审批和复核仍需另行操作 |
| 能否由业务结果反过来推动新一轮规划并判断全部目标达成 | 当前没有实现。单批次结束即进入收尾 |
| 模拟完成是否代表真实验证结论 | 不代表。需要分别查看模拟来源、业务记录、人工复核结果及其依据 |

进一步阅读可从 [任务调用链](../pentora/tasks/docs/调用链.md)、[引擎架构与调用链](../pentora/engine/docs/引擎架构设计与调用链.md)、[资产图设计](../pentora/graphs/asset/docs/资产图架构设计.md)、[探索图设计](../pentora/graphs/exploration/docs/探索图架构设计.md) 和 [数据库表](数据库表.md) 进入。原阶段测试结果见 [引擎缺陷修复与 MVP 验收报告](../pentora/engine/docs/引擎缺陷修复与MVP验收报告.md)。
