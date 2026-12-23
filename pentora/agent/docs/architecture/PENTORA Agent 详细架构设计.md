# PENTORA Agent 详细架构设计

**评审稿 v1.0 · 2026-12-20 · 本地合成文档场景**

设计基线为 PENTORA 工作树 585543e、PostgreSQL 核心结构版本 33（[pentora/database.py:9-12](../../../database.py#L9-L12)）。本文只定义架构与可观察契约。**已有**表示当前源码或现有测试中可定位的行为，**建议**表示 MockAgent 2.0 的开发目标，**延期**表示不在本阶段验收。字段表中的建议名称用于沟通数据含义，不要求每组字段都新建类。源码定位相对 PENTORA 项目根目录。

## 1. 设计决策

**保留三个执行组件，增加独立的用户会话入口。** 一次运行由 GoalsAgent 准备目标，PlannerAgent 发布一个预置批次，共享的 WorkerAgent 处理独立文档。MainAgent 接受用户发起的本地回合，即使任务尚未开始或已无活动运行，也能做受限查询。任务是否可运行由任务服务决定，什么时候调用组件由 Engine 决定，业务数据是否可写由业务服务在事务中决定。

| 参考依据 | 在 PENTORA 中的取舍 |
|---|---|
| [ARTEX 协作总览](ARTEX_Agent协作架构总览.md) | 保留组件与运行循环分离。沿用单应用一个 Engine、一个活动运行，不复制多任务登记与排队 |
| [Goals 剖析](../goals/ARTEX_GoalsAgent源码剖析.md) | 将一次性初始化保留为现有 Python 协议。直接使用服务返回的目标 ID，避免按全图差集辨认新目标 |
| [Planner 剖析](../planner/ARTEX_PlannerAgent源码剖析.md) | 区分等待、工作发布和目标判断。保留 Python 单批次返回契约，不把 ARTEX 的目标判断布尔值翻译为工作列表 |
| [Worker 剖析](../worker/ARTEX_WorkerAgent源码剖析.md) | 共享只读依赖，执行状态归每次调用。仅由现有 Worker 协程进入，避免旁路突破并发上限 |
| [Main 剖析](../main/ARTEX_MainAgent源码剖析.md) | 保留按任务占用、按分段查看、按请求取消。回合与工作运行分别结束 |
| [PENTORA 适配建议](PENTORA_Agent架构适配建议.md) | 将角色约束落到现有对象、事务和可重复验证的同步点。控制请求只允许显式动作 |

**验收时分别回答三个问题。** 批次是否处理完，看 Engine 回执和任务结算。业务目标是否达成，看探索和 Goal 的业务状态。候选项是否经过人工确认，看 Finding 的验证状态与复核依据。合成文档核对只能回答第一项。本文不设计真实模型、工具、外部访问、漏洞识别或自主规划。

## 2. 对象、装配与生命周期

### 2.1 运行时的持有关系

~~~text
应用生命周期
├─ TaskService → TaskRepository、TaskManager → 当前 TaskRuntime
│                                           └─ EngineControl → 公共 Engine
├─ Engine → 当前 EngineRuntime → Components
│          ├─ Planner 协程 → GoalsAgent、PlannerAgent
│          └─ N 个 Worker 协程 → 同一个 WorkerAgent
├─ ExplorationService、AssetService、FindingService
└─ 建议独立装配 MainAgent → 按任务登记的用户回合
~~~

图中箭头同时标出持有和调用关系。组件由 Components 持有，协程按需调用组件。EngineControl 与 EngineRuntime 引用同一批组件。TaskManager.active_runtime 与 Engine.active_runtime 分别用于任务控制和实际运行，以 task_id、run_id 核对，不复制一套任务状态。

| 层次 | 创建者、作用域与退出条件 | 不能承担的职责 |
|---|---|---|
| **已有** 公共服务 | create_app 生命周期创建共享服务。assemble_engine 组装 Engine 与 TaskManager。应用关闭时由拥有方统一关闭 | Agent 不创建第二个 Engine、连接池、任务管理器或服务副本 |
| **已有** TaskRuntime | TaskManager.register 经 runtime_factory 创建。持有任务号、探索号、运行号、配置、控制器、线程句柄和观察信息。暂停时仍占唯一名额 | 不执行文档核对，不保留 Worker 的业务工作副本 |
| **已有** EngineRuntime | Engine.start 为运行创建线程和 asyncio 事件循环。持有事件队列、工作队列、gate、结束信号、计时器、活动工作及统计 | 不执行 SQL，不决定授权范围，不直接修改任务终态 |
| **已有** 三个执行实例 | 业务夹具每次工厂调用构造一组。建议明确每个 run_id 一组，普通恢复复用，中断后新运行重建 | 不持有长期数据库连接、线程所有权或另一套预算 |
| **已有** 调度协程和 WorkExecution | 一个 Planner 协程和 N 个 Worker 协程。WorkExecution 在单次工作准入后登记，保存工作号、协程句柄、开始时间、取消原因、结果、结束标志，退出时摘除 | 同一 Worker 协程可先后处理不同工作，不能长期绑定某个 Intent |
| **建议** 调用局部数据 | 调用者传入值和本次临时变量组成。只在调用期间有效，取消后完成清理再退出 | 不把连接、当前文档、异常、最后结果放进共享 Agent 字段 |
| **已有** 持久记录 | 由服务写入任务、运行、探索、节点、资产、发现和活动。保留到相应业务生命周期结束 | 记录存在不能证明协程仍活跃。数据库没有保存可直接恢复的 Python 实例 |
| **建议** MainAgent | 本地测试应用显式创建一个，绑定独立的会话事件循环。每任务至多一个活动回合，应用退出时先关闭入口再等回合清理 | 不进入 Components，不占 Worker 配额，不接管任务生命周期 |

源码依据为 [pentora/server/app.py:37-65](../../../server/app.py#L37-L65)、[pentora/server/engine.py:10-24](../../../server/engine.py#L10-L24)、[pentora/server/engine.py:76-98](../../../server/engine.py#L76-L98)、[pentora/tasks/runtime.py:130-153](../../../tasks/runtime.py#L130-L153)、[pentora/tasks/manager.py:41-55](../../../tasks/manager.py#L41-L55)、[pentora/engine/engine.py:18-60](../../../engine/engine.py#L18-L60)、[pentora/engine/runtime.py:11-94](../../../engine/runtime.py#L11-L94)、[pentora/engine/runtime.py:234-260](../../../engine/runtime.py#L234-L260)。

### 2.2 装配时序

1. **已有。** 创建任务时，任务仓储在同一事务初始化探索、起始事实、约束、授权范围和任务。起始事实记录用户原始目标，尚未创建业务 Goal。见 [pentora/tasks/repository.py:63-98](../../../tasks/repository.py#L63-L98)、[pentora/graphs/exploration/service.py:93-102](../../../graphs/exploration/service.py#L93-L102)。
2. **已有。** 启动先检查状态、授权、配置和名额，再预留运行编号。runtime_factory 收到任务号、探索号、运行号和配置。现有 agent_factory 只收任务号、运行号、探索服务、资产服务。业务测试用闭包补充任务和发现项服务。工厂只能组装组件，预留编号不代表运行事务已提交。见 [pentora/tasks/service.py:171-201](../../../tasks/service.py#L171-L201)、[pentora/engine/tests/test_business.py:19-27](../../../engine/tests/test_business.py#L19-L27)。
3. **已有。** EngineControl 延迟启动线程。任务服务在提交时重新锁定任务、核验原状态、运行号及配置，创建运行记录并保存生命周期活动。预算同步后 EngineRuntime.activate 才放行，首次放行只发一次 start。没有注入组件时任务等待结束，不自动使用 Mock。见 [pentora/tasks/service.py:203-252](../../../tasks/service.py#L203-L252)、[pentora/engine/runtime.py:112-131](../../../engine/runtime.py#L112-L131)、[pentora/engine/runtime.py:195-211](../../../engine/runtime.py#L195-L211)。
4. **建议。** 保留工厂签名。装配时绑定 task_id、run_id 和服务引用，探索号从首次合法写回事务中返回的节点取得。需要在装配时显式绑定探索号的场景可由外层只读配置提供，写入仍按任务归属校验。避免为取得缺失字段在启动事务提交前读取新运行。
5. **已有。** 运行结束时 Engine 收集取消与退出结果，任务观察线程接管结算，写入任务、运行及审计。资源仍活跃或提交待核实时保留名额。见 [pentora/engine/runtime.py:55-110](../../../engine/runtime.py#L55-L110)、[pentora/server/engine.py:52-73](../../../server/engine.py#L52-L73)、[pentora/tasks/manager.py:82-135](../../../tasks/manager.py#L82-L135)、[pentora/tasks/service.py:255-332](../../../tasks/service.py#L255-L332)。

### 2.3 共用数据契约

| 数据 | 字段与含义 | 归属与校验 |
|---|---|---|
| 运行身份 | task_id、run_id 为正整数，exploration_id 为任务绑定的探索编号。source 固定为 mock | 已有工厂绑定前两项。建议在已提交业务引用中附加探索号，拒绝错任务、错运行、错探索 |
| 运行配置 | budget、llm_profile_id、scope、constraints 由任务模块准备。模型引用在本地场景不触发调用 | 已有 RuntimeConfig。Agent 只消费必要的配置，不能延长时间或扩大范围 |
| EngineEvent | run_id、kind、可选 work_id、单调时间 at。kind 当前仅 start 和 wake | 已有 Engine 产生。wake 不承载新的任意任务内容 |
| 单次调用上下文 | 建议包含角色、运行身份、调用序号、可选 work_id、开始采样点、取消观察信号、测试同步点。Main 使用请求号和分段，运行号可空 | 局部数据即可。线程只接收不可变值和线程安全信号，不从数据库线程操作 asyncio 队列 |
| CheckResult | work_id 对应输入，records 为非负整数，source 必须为 mock | 已有 Worker 回执，Engine 校验。布尔值不能充当编号或数量 |
| EngineResult | run_id、state、completed、records、error、simulated | 已有引擎最终结果。completed 为已确认工作数，records 为核对记录数。二者均不等于图节点数 |
| 业务引用 | 建议关联目标 ID、Intent ID、样本名、事实 ID、资产 ID，以及可选的发现项、快照和绑定 ID | 现有业务夹具已有这些值。优先保存于现有节点载荷和真实关系中，不扩充 EngineResult 为全量图快照 |

现有类型见 [pentora/engine/models.py:9-65](../../../engine/models.py#L9-L65)、[pentora/tasks/runtime.py:13-31](../../../tasks/runtime.py#L13-L31)。调用序号只用于定位一次调用，不提供数据库幂等保证。每次同步业务操作在同一执行线程内取得和归还连接，不跨 await 保留事务。

## 3. GoalsAgent 详细设计

**职责。** 为当前合成运行准备可查询的目标，将目标文本交给 Planner，并保留与持久化目标的一一对应关系。**非职责。** 不改写任务原始目标和起始事实，不发布工作，不判定目标达成，不启动 Planner 协程。

**已有。** GoalsAgent 为 Python 协议。基础 Mock 返回固定文本元组，业务场景通过局部 Goals 实例写入一个 open 目标，保存 goal_id。见 [pentora/engine/models.py:37-38](../../../engine/models.py#L37-L38)、[pentora/engine/tests/mocks/__init__.py:9-17](../../../engine/tests/mocks/__init__.py#L9-L17)、[pentora/engine/tests/mocks/documents.py:50-59](../../../engine/tests/mocks/documents.py#L50-L59)。

### 3.1 字段与依赖

**建议。** 由每次运行的 agent_factory 创建一个 GoalsAgent。首次放行后才初始化。初始化结束后只保留结果与依赖，随本次运行释放。

| 字段 | 设计 |
|---|---|
| task_id、run_id、source | 由工厂绑定，整个运行不变。现有夹具通过闭包携带 |
| tasks、graph | 复用 TaskService.run_transaction、ExplorationService.create_node。没有直接资产或发现项写入需要 |
| target_text | 建议将固定的“模拟文档核对”作为只读场景输入。任务原始 goal 仍由任务模块持有 |
| goal_id、目标引用 | 已有单目标编号。建议提交后一次性发布只读引用，包含目标编号、探索号、运行号、文本和来源。未提交时为空 |
| fail、同步点 | 仅测试装配使用。控制异常与提交顺序，不作为业务状态 |

### 3.2 实例方法和一次调用

**goals。** 无显式业务参数。Engine 的 Planner 协程通过首次准入后调用，异步返回有序文本元组。建议当前合成场景严格要求一个非空、去除首尾空白的文本。多目标用法延期。调用者通过本次运行已提交的目标引用获得 ID，保持 Engine 协议不变。

1. 检查当前调用尚未取消、样本有效。进入任务写回事务，检查运行号、授权和场景精确范围。使用探索服务创建 goal/open，写入模拟来源、任务号、运行号及文本。
2. 从业务服务取回节点号和探索号，离开事务成功后发布引用，再返回文本。建议提供只读的“取得已提交目标”能力给 Planner，未就绪时明确拒绝。不要根据同名文本或全图差集推断归属。
3. 普通 wake 不再调用 goals。建议同一实例完成后重复读取直接返回原结果，初始化进行中拒绝第二个调用。当前正常调度由单个 Planner 协程保证顺序，基础 Mock 没有独立的并发防重能力。
4. 输入或写入异常使调用失败，取消继续向上传播。提交前失败不发布引用。提交结果不确定时禁止自动重复创建，按任务、运行和模拟来源复查。发生多条匹配时交由人工定位。调用退出清理临时引用和连接，成功的不可变目标引用随运行保留。

**延期。** 跨运行继承目标、批量分解、目标评估及自动补写。当前任务创建的 origin 与本场景新 Goal 可通过同一探索追溯。现有通用 create_node 未自动建立 origin 到 Goal 的边，不能将该边列为当前基线。参见 [pentora/graphs/exploration/service.py:134-149](../../../graphs/exploration/service.py#L134-L149)、[pentora/graphs/exploration/service.py:190-197](../../../graphs/exploration/service.py#L190-L197)。

## 4. PlannerAgent 详细设计

**职责。** 消费明确事件和已初始化目标，按固定脚本选择等待、空批次或一次发布工作。**非职责。** 不创建 Worker、不操作队列、不计时、不结算任务、不通过工作数量更新 Goal 或探索状态。

### 4.1 字段与依赖

**建议。** 由同一个 agent_factory 将目标读取入口交给 Planner。Planner 自身只被该运行的一个调度协程顺序调用。

| 字段 | 设计 |
|---|---|
| task_id、run_id、tasks、graph | 运行身份及真实事务、节点、边服务。每运行一个 Planner，复用至运行结束 |
| 目标读取入口 | 已有夹具直接读取 goals_agent.goal_id。建议只读访问已提交的目标引用，核对文本及归属，不调用初始化方法 |
| documents、wait | 只读样本序列和是否先等待的脚本。每份样本有本批唯一名称、合成文本和预期结果。预期值供测试断言，不由 Worker 直接复制为结果 |
| work、published_ids | 已有闭包字典。建议先在局部构造，再一次性发布只读映射及有序编号。发布后拒绝第二次建批，Worker 只读 |
| events、entered、fail | 仅测试记录调用顺序和故障位置。Engine 的 waiting_for_wake 才决定能否接收通知 |

### 4.2 plan 输入、返回与调用时机

**已有。** plan 接收本运行的 EngineEvent 和目标文本元组。输入校验及返回契约见 [pentora/engine/models.py:41-44](../../../engine/models.py#L41-L44)、[pentora/engine/runtime.py:195-232](../../../engine/runtime.py#L195-L232)。业务场景见 [pentora/engine/tests/mocks/documents.py:62-77](../../../engine/tests/mocks/documents.py#L62-L77)。

| 返回值 | 语义及后续行为 |
|---|---|
| None | 本次没有发布工作。Engine 进入等待，直到接收有效 wake、被取消或超时。不能反复立即调用 |
| 空元组 | 明确发布零项工作。Engine 经正常批次收尾，不表示目标已达成 |
| 非空元组 | 每项为唯一正整数 Intent 主键。Engine 校验整批后分发，等所有工作确认后结束 |
| 异常或非法结果 | 本轮失败并交由 Engine 收尾。不得把异常转换成空批次 |

**建议执行步骤。** 先比对事件运行号、目标引用及文本。等待分支立即返回，不持有事务。需要发布时，在一个 run_transaction 内为每份文档写入 intent/open 和 Goal 指向 Intent 的 spawns 边。将 document、goal_id、task_id、run_id 和 source 写入载荷。全部成功后发布工作映射，最后归还编号。任一边失败时整批计划回滚，早先独立提交的 Goal 保留。异常或取消释放局部映射，不发布半批编号。

**通知契约。** [pentora/engine/runtime.py:155-161](../../../engine/runtime.py#L155-L161)、[pentora/engine/engine.py:124-131](../../../engine/engine.py#L124-L131) 只在已提交、运行中、gate 开放且明确等待时接受 wake。队列已有事件时可合并。接受后若先停止，事件可能未消费。批次发布后无第二批。控制结果未知时不能伪造 False 或重复派发。**延期** 持久化触发列表、多轮规划、自动重领、心跳和最后一轮判断。

## 5. WorkerAgent 详细设计

**职责。** 按本运行已发布的工作编号核对一份本地文档，将该份结果和关联写入同一业务事务，提交后返回回执。**非职责。** 不选择下一个工作、不改变并发上限、不重新派发、不自行更新任务状态，不通过资产关联授予权限。

### 5.1 实例、调用与存储的分界

**建议。** 由 agent_factory 在创建 Planner 的同时构造一个 Worker。两者共用一份按运行隔离的工作映射，只有 Planner 有发布权。退出后不得将实例复用到下一次运行。

| 位置 | 字段及含义 |
|---|---|
| 运行级 Worker | task_id、run_id、source、只读工作映射，TaskService、ExplorationService、AssetService、FindingService 的共享引用。所有执行协程使用同一个实例 |
| 单次工作描述 | work_id 就是 Intent 主键，另有 goal_id、document 和固定文本。只接受本批已发布编号，不能用任意数据库主键代替 |
| 调用局部 | 本次样本文本、标题是否存在、业务事务连接、事实及候选引用、回执。不同调用不得复用这些可变字段 |
| Engine 所有 | WorkExecution.handle、started、cancel_reason、result、ended。由运行循环登记和摘除，Agent 不替它创建另一套工作状态 |
| 测试观测 | 现有 active、peak、seen、entered、release、cancelled。建议补充按工作号独立的进入、允许提交、允许返回、清理完成信号。现有 cancelled 是观测取消的信号，不能当作资源已释放 |

源码依据为 [pentora/engine/tests/mocks/__init__.py:38-77](../../../engine/tests/mocks/__init__.py#L38-L77)、[pentora/engine/runtime.py:11-53](../../../engine/runtime.py#L11-L53)、[pentora/engine/runtime.py:234-260](../../../engine/runtime.py#L234-L260)。并发上限取 EngineConfig.workers，默认 2，合法范围 1 至 8，数据库 max_workers 同样限制为 1 至 8。见 [pentora/engine/models.py:9-19](../../../engine/models.py#L9-L19)、[pentora/pentora_sql/schema.sql:132-149](../../../pentora_sql/schema.sql#L132-L149)。

### 5.2 check 接口和一次调用

**已有。** check 异步接收一个工作号并返回一份 CheckResult。基础 Mock 负责进入、等待、取消和退出观测，业务子类的 process 将同步写入移出事件循环。见 [pentora/engine/tests/mocks/documents.py:25-49](../../../engine/tests/mocks/documents.py#L25-L49)、[pentora/engine/tests/mocks/documents.py:79-119](../../../engine/tests/mocks/documents.py#L79-L119)。

1. **准入。** Engine 从队列取号，短时串行复核授权，再登记 WorkExecution。Worker 在本批工作映射中查找输入，未知编号直接失败。建议在任何写入前核对该工作属于本运行的已提交计划。测试等待点放在正式事务外。
2. **核对。** 仅读取预设文本的标题字段。固定样本 A 有标题，B 的标题为空。预期的空标题属于正常业务结果，不抛执行异常。生成文档名、目标编号、工作编号和布尔观察值。
3. **持久化。** 在一个同步线程中进入 run_transaction，复核任务仍运行及授权仍满足。用探索服务让 open Intent 进入 running。资产服务登记或复用合成子域名，在本任务下建立关联。写入 fact/confirmed、资产锚点和 Intent 指向 Fact 的 yields 边。
4. **可选候选项。** 仅 B 通过 FindingService 的合成来源参数创建未确认项，服务负责同步 candidate 节点、资产锚点和活动。候选节点通过 derived_from 指向事实。导入固定快照元数据，建立任务归属，随后绑定并由服务记录活动。不得通过通用节点接口直接创建 Finding。
5. **完成。** 以完整载荷更新 Intent 为 done，保留输入引用并附加 fact_id、asset_id。B 另含 finding_id、snapshot_id、binding_id。离开事务成功后返回输入编号、1 条核对记录和 mock 来源。Engine 再核对回执与结束条件，累计确认数量。
6. **退出。** 在 finally 内归还本次资源，释放测试占用。工作协程仍归 Engine，可回到等待状态。Engine 摘除 active_work 记录。只有正常确认才推进工作队列完成计数。工作失败时走整批失败路径，不能让队列看起来全部完成。

### 5.3 故障与并发约束

**已有。** 任务行在 run_transaction 内被锁定。因此两个核对协程可以同时活跃，但同一任务的业务写回事务会串行。running 到 done 在同一事务中，外部读者可能只看到 open 和 done。不能用数据库中 running 数量证明并发上限。见 [pentora/tasks/repository.py:40-46](../../../tasks/repository.py#L40-L46)、[pentora/tasks/service.py:51-62](../../../tasks/service.py#L51-L62)。

**建议。** 授权失败不放行。业务写入失败向上传播，回滚整份文档，其他已提交文档留存。同步线程已经开始后，取消协程不会自动终止该线程。现有场景通过运行级取消事件在提交前检查，适合整批取消。建议为每次调用单列退出确认，区分取消请求、协程已观察、写入线程已退出和提交结果已确认。工作级取消与再次领取延期。

**提交与回执之间的窗口。** 提交前观察取消应回滚。若已经提交，迟到的回执不再增加终态运行计数，也不应删除已提交事实。数据库确认丢失时按 Intent 与关联查询，不自动重复写入。当前没有跨事务恰好一次保证。

## 6. MainAgent 独立会话设计

### 6.1 范围和实例字段

**已有。** Components 只有 goals、planner、worker。main_sessions 保存 exploration_id、seq、created_at，主键为探索号和分段序号。activity 允许 main_seg，但 ExplorationService.record_activity 当前固定追加人工 note。现有表和接口不构成完整对话历史、用户权限系统或会话占用协议。参见 [pentora/engine/models.py:51-55](../../../engine/models.py#L51-L55)、[pentora/pentora_sql/schema.sql:65-83](../../../pentora_sql/schema.sql#L65-L83)、[pentora/pentora_sql/schema.sql:458-462](../../../pentora_sql/schema.sql#L458-L462)、[pentora/pentora_sql/schema.sql:829-830](../../../pentora_sql/schema.sql#L829-L830)、[pentora/graphs/exploration/service.py:228-241](../../../graphs/exploration/service.py#L228-L241)、[pentora/graphs/exploration/store.py:421-437](../../../graphs/exploration/store.py#L421-L437)。

**建议。** MainAgent 仅负责一个本地用户回合的受理、数据投影、显式命令转交、回复和资源回收。测试装配方在应用服务就绪后创建一个实例，使用测试调用方的 asyncio 循环。它不随 EngineRuntime 退出，不启动常驻会话线程。第一阶段不增加 HTTP 路由、前端或数据库表。

| 字段 | 含义、作用域和限制 |
|---|---|
| tasks、graph、assets、findings | 应用级共享服务。只读从这些服务获取当前任务可见数据。控制仅通过已校验的任务入口 |
| active_by_task | 当前应用内按任务号索引的活动回合。每任务最多一个，分段不同也不能并发占用。不是数据库任务队列 |
| owner_loop、closing | 标识会话所属循环和关闭阶段。只在所属循环登记和清除占用，变更过程不跨异步等待。其他线程须投递到所属循环 |
| turn_id、request_id | 前者由本地受理方生成，每轮唯一。后者由调用方提供，用于追踪请求。取消必须匹配任务和当前 turn_id，避免旧请求误伤新回合 |
| segment、caller、expected_run_id | 分段归属当前探索。caller 来自可信测试装配，包含只读或控制权限，不能由消息正文声明。只读可不指定运行，控制必须明确预期运行 |
| handle、cancel_requested、finished、phase | 回合局部的异步句柄、取消标记、结束确认及阶段。phase 可为已受理、读取中、提交控制中、清理中。状态不写入 tasks 或 agent_runs |
| reply、control_result | 本次调用方持有的完成结果。回合清理后不在公共映射中保留全部历史。建议只返回最小合成摘要和必要标识 |

### 6.2 对外方法与消息结构

以下为**建议接口**。方法名称用于后续开发对照，所有行为都可在 Python 测试进程直接调用。

| 方法 | 输入 | 输出与承诺 |
|---|---|---|
| submit | 可信调用者、任务号、请求号、可选分段、明确的查询或控制请求 | 验证格式及访问权，原子占用任务键。成功返回回合号和可等待的本地完成凭据。忙碌、关闭中或未授权直接拒绝，不排队 |
| status | 调用者、任务号，可选回合号 | 只返回本调用者可见的占用、阶段和取消请求状态。不泄露消息内容，不替代任务状态查询 |
| wait | 受理时的完成凭据，可选本地等待期限 | 返回实际回复或明确的等待超时。超时只结束等待，不取消后台回合。凭据在占用清除后仍能取得结果 |
| cancel | 调用者、任务号、回合号 | 当前回合才接受取消。重复请求只报告已请求，旧编号报告不匹配。收到取消请求不代表控制操作已撤销 |
| close | 应用关闭信号和本地等待期限 | 拒收新回合，取消可取消的等待，等待已提交操作和后台线程。未退出时报告清理待确认，不能误报成功 |

**输入。** 查询操作使用固定枚举，如任务摘要、目标列表、工作详情、事实与资产关联、合成候选状态、最近生命周期。可选字段仅包含业务 ID、过滤条件和有界分页。控制请求另含 action、expected_run_id、显式确认及必要的停止原因。文本仅作合成展示，不解析自然语言来触发动作。没有分段时使用本地默认段 0，不为只读查询隐式建档。指定正分段时先在当前探索的会话列表中验证，不能用另一任务的分段记录。

**输出。** 每份回复包含任务号、请求号、回合号、分段、模拟来源、结果分类和可展示摘要。只读结果附业务记录 ID 和读取时的运行号。控制回复另带请求动作、原运行号、实际运行号、已确认任务状态或待复核原因。忙碌、输入无效、无权访问、运行已更换、已取消、失败、控制待复核分开表达。错误中不回传连接串、请求头、原始日志和堆栈。

### 6.3 一次回合怎么执行

1. 在受理时检验调用者、请求类型和任务可见性。异步检查结束后重新检查 closing 和占用，连续完成占用、句柄登记和退出回调绑定。登记中途失败立即撤销。任务尚未开始或已终态时允许读取可见历史，已软删除任务按公共入口返回不可见。
2. 查询仅调用 TaskService.detail、dashboard、history，探索服务的节点、边、锚点和分段查询，资产服务按 task_id 查询，发现项服务按任务和发现编号查询。不得使用“当前活动任务”替代请求任务。多服务独立查询不保证同一时点快照。需要运行一致性时读前读后核对运行号和状态，变化则标记结果过期，不能宣称原子快照。
3. 显式控制先核验权限和确认标志，再复用任务服务。同步服务调用交给独立线程，禁止阻塞 Engine 循环。收到结果后区分任务实际状态和请求意图。用户请求停止时任务可能已经自然完成，应返回真实结算结果。
4. 取消发生在派发之前，禁止进入控制服务。派发之后，只取消对话层的进一步处理，保留后台操作引用直至确认。即使用户不再等候，控制仍可能生效。停止会话不会隐式调用任务停止。暂停、停止任务也不应销毁 Main 自身或丢弃正在返回的控制回执。
5. 清理时等待本轮同步操作真正退出，按任务号和回合身份条件移除占用，再完成一次回复。错误、取消、尚未进入协程就被取消均应走同一清理责任。调用者离线后仍由受理方负责观察异常。应用关闭先停止接收会话，再收尾已派发操作，最后让既有任务关闭链路接管。

只读依据为 [pentora/tasks/service.py:69-85](../../../tasks/service.py#L69-L85)、[pentora/graphs/exploration/service.py:294-324](../../../graphs/exploration/service.py#L294-L324)、[pentora/graphs/exploration/service.py:351-361](../../../graphs/exploration/service.py#L351-L361)、[pentora/graphs/asset/service.py:93-115](../../../graphs/asset/service.py#L93-L115)、[pentora/findings/service.py:55-72](../../../findings/service.py#L55-L72)、[pentora/findings/service.py:180-193](../../../findings/service.py#L180-L193)。

### 6.4 控制边界和待评审缺口

| 操作 | 2.0 建议规则 |
|---|---|
| 查询 | 默认只读，包括暂停和终态。只展示当前任务允许看到的字段。不能因读取记录而自动恢复、唤醒或增加授权 |
| 暂停 | 明确控制权限、确认、匹配运行号且任务为 running。由 TaskService 检查，等待暂停确认 |
| 恢复 | 只开放同一活动运行 paused 的普通恢复。中断后创建新运行仍使用原任务入口，暂不委托给 Main |
| 停止任务 | running 或 paused 且匹配预期运行，要求明确原因。沿用 StopRequest、脱敏规则与原有结算 |
| 不开放 | 创建、启动、删除、改范围、改归属、人工确认候选、自动唤醒、执行任意文本指令。测试人工备注可在会话外经既有服务单独建立 |

**建议新增的最小前置条件。** 现有 TaskService.control 仅接收任务号、动作和原因。其内部提交校验的是服务本次读到的状态，无法辨认用户原先看到的旧运行。Main 先查详情再调用 control 仍有时间窗口。建议后续在现有任务服务受控路径增加可选预期运行号和允许的前置状态校验，在取得已有命令锁并读取当前任务后、发出任何控制操作前比对。保留原提交阶段复核。不能在 Main 外层先持有同一命令锁再调用 control。若本项尚未实现，Main 只开放查询和拒绝路径验证，不能宣称已具备安全的运行级控制。依据为 [pentora/tasks/service.py:87-98](../../../tasks/service.py#L87-L98)、[pentora/tasks/service.py:153-186](../../../tasks/service.py#L153-L186)、[pentora/tasks/service.py:226-239](../../../tasks/service.py#L226-L239)、[pentora/tasks/manager.py:30-41](../../../tasks/manager.py#L30-L41)。

**延期。** 身份认证平台、分布式占用、跨进程请求去重、完整聊天历史、前端推送和自动会话续接。现阶段只验证可信本地调用方，任务范围授权不能替代用户控制权限。

## 7. 运行控制与异常责任

### 7.1 状态和时间只有一个控制来源

**已有。** 创建后只能从 created 启动。running 可暂停，paused 与 interrupted 可恢复，running、paused、interrupted 可按原规则停止。普通暂停保留运行号，中断后恢复创建新运行。completed、failed、timeout、stopped 都是逻辑终态。TaskService 承担转换，TaskManager 串行化控制，Agent 只能返回结果或传播异常。参见 [pentora/tasks/lifecycle.py:27-69](../../../tasks/lifecycle.py#L27-L69)、[pentora/tasks/service.py:171-223](../../../tasks/service.py#L171-L223)、[pentora/tasks/repository.py:11-25](../../../tasks/repository.py#L11-L25)。

| 触发点 | 既有机制 | 对下一阶段 Agent 的要求 |
|---|---|---|
| 普通暂停 | EngineRuntime 关闭 gate，标记 pausing，等待 planning 和 active_work 清空再确认。超时可撤销。数据库提交失败由任务层修复 | 已准入调用允许完成。不要持有任务行锁等待恢复，也不要自行启动下一项 |
| 恢复 | 先校验授权及配置，控制器延迟恢复，事务提交后同步剩余预算并重新放行 | 同运行继续使用原目标与批次。恢复本身不等于发送 wake |
| 授权失效 | 准入检查返回非真则停止，检查异常则失败。任务观察线程另有冻结与复核路径 | 未获明确授权不写入。强制冻结不能当作可随意撤销的普通暂停 |
| 限时 | 任务层以 UTC 锚点配合单调时钟计算，暂停时间不消耗剩余预算。引擎扣除跨线程传递耗时。零秒配置表示不限时 | Agent 不拥有第二个任务截止时间。测试等待上限不得写成业务超时 |
| 异常或取消 | 循环意外退出触发 failed。结束后取消未结束协程并收集异常，运行线程退出才有最终结果 | 异常不得伪装为正常空批次。清理后重新传播取消。不能用 finally 无条件返回成功 |
| 控制超时 | 未派发的 Future 可撤销，已完成的取真实结果，已开始但未知的保留操作句柄继续核实 | Main 显示待复核。未确认前禁止重复发起同一控制。任务实际状态以复核结果为准 |
| 终止和自然完成竞争 | Engine 记录首次结束意图，TaskService 结合真实退出状态和当前运行号结算。停止已受理但线程还活着时观察者等待 | 不提前清空引用，不让迟到结果覆盖新运行，不把停止请求文本当成最终状态 |

依据为 [pentora/tasks/runtime.py:144-149](../../../tasks/runtime.py#L144-L149)、[pentora/engine/engine.py:61-123](../../../engine/engine.py#L61-L123)、[pentora/engine/runtime.py:78-193](../../../engine/runtime.py#L78-L193)、[pentora/server/engine.py:25-67](../../../server/engine.py#L25-L67)、[pentora/tasks/manager.py:82-133](../../../tasks/manager.py#L82-L133)、[pentora/tasks/service.py:255-332](../../../tasks/service.py#L255-L332)。

### 7.2 持久化和业务约束

| 数据 | 当前实际语义与边界 | 源码依据 |
|---|---|---|
| tasks、agent_runs | tasks.exploration_id 指向探索。运行表通过 task_id 归属任务。逻辑 completed 对应 done 和 done，stopped 对应 done 和 stopped，timeout 对应 timeout 和 stopped。interrupted 在任务表表现为 paused，需结合中断原因解释 | [pentora/pentora_sql/schema.sql:636-668](../../../pentora_sql/schema.sql#L636-L668)、[pentora/pentora_sql/schema.sql:132-149](../../../pentora_sql/schema.sql#L132-L149)、[pentora/tasks/repository.py:11-25](../../../tasks/repository.py#L11-L25)、[pentora/tasks/repository.py:135-155](../../../tasks/repository.py#L135-L155) |
| explorations、exploration_nodes | 探索可为 open、achieved、failed。节点状态按类型约束。节点载荷中的 run_id 和业务编号用于追溯，不是关系型外键。content_version 只在状态、载荷或阻塞原因实际变化时递增，不具备乐观锁语义 | [pentora/pentora_sql/schema.sql:311-351](../../../pentora_sql/schema.sql#L311-L351)、[pentora/graphs/exploration/store.py:108-119](../../../graphs/exploration/store.py#L108-L119) |
| exploration_edges、exploration_anchors | 区分有方向的节点关系与节点到资产的锚点。相同节点和资产只保留一个锚点。历史删除依赖业务保护，不能只依赖级联外键 | [pentora/pentora_sql/schema.sql:296-310](../../../pentora_sql/schema.sql#L296-L310)、[pentora/pentora_sql/schema.sql:800](../../../pentora_sql/schema.sql#L800)、[pentora/pentora_sql/schema.sql:1109-1112](../../../pentora_sql/schema.sql#L1109-L1112)、[pentora/graphs/exploration/service.py:172-181](../../../graphs/exploration/service.py#L172-L181) |
| assets、task_asset_links | 全局资产可被多任务复用。数组、关联表与触发器沿用现有写入路径。授权只认批准范围，不能从公司归属、资产匹配或事实覆盖反推 | [pentora/pentora_sql/schema.sql:160-165](../../../pentora_sql/schema.sql#L160-L165)、[pentora/pentora_sql/schema.sql:481-489](../../../pentora_sql/schema.sql#L481-L489)、[pentora/pentora_sql/schema.sql:839](../../../pentora_sql/schema.sql#L839)、[pentora/pentora_sql/schema.sql:1056](../../../pentora_sql/schema.sql#L1056)、[pentora/tasks/repository.py:99-106](../../../tasks/repository.py#L99-L106) |
| findings、证据快照及绑定 | 业务 finding_id 与图节点 node_id 分开。快照要先归属当前任务才能绑定。候选状态和审计由真实服务记录产生，不接收伪造的已验证结论 | [pentora/pentora_sql/schema.sql:388-432](../../../pentora_sql/schema.sql#L388-L432)、[pentora/pentora_sql/schema.sql:538-542](../../../pentora_sql/schema.sql#L538-L542)、[pentora/pentora_sql/schema.sql:715-733](../../../pentora_sql/schema.sql#L715-L733)、[pentora/findings/service.py:129-179](../../../findings/service.py#L129-L179)、[pentora/graphs/exploration/service.py:363-417](../../../graphs/exploration/service.py#L363-L417) |
| activity、main_sessions | 任务结算将模拟统计置于 task_lifecycle 的 metadata.execution。会话分段索引、人工备注、发现项活动和内存事件各自独立。普通日志不保存原始合成快照、凭据、消息全文或异常堆栈 | [pentora/tasks/repository.py:174-193](../../../tasks/repository.py#L174-L193)、[pentora/server/engine.py:61-67](../../../server/engine.py#L61-L67)、[pentora/graphs/exploration/service.py:228-241](../../../graphs/exploration/service.py#L228-L241) |

**事务顺序。** 任务创建、运行准入、目标、整批计划、每份文档、任务结算分别提交。成功阶段不随以后阶段失败而撤销。目标失败无可分发计划，计划失败可留下目标，单文档失败可留下已完成的其他文档。发生取消时，之前已提交的 open 工作可留作历史，不推断它们以后会自动运行。执行阶段仅在原 run_transaction 中传递同一个连接。业务服务自己管理未借用的连接。终态任务和已删除任务继续受 [pentora/tasks/access.py:6-14](../../../tasks/access.py#L6-L14) 保护。

**不可混用的信号。** wake 是内存唤醒，不能证明已消费。CheckResult 是协程回执，不能证明目标达成。activity 是可追溯记录，不能当作任务控制队列。线程结束证明执行资源退出，数据库最终状态仍需任务层提交。当前没有把这四项绑定成同一事务的机制，本阶段也不新增。

## 8. MockAgent 2.0 验证设计

### 8.1 本地输入和独立判定依据

**已有基线。** 采用 [pentora/engine/tests/mocks/documents.py:15-23](../../../engine/tests/mocks/documents.py#L15-L23) 的固定文档。用隔离的临时 PostgreSQL 和合成记录，在进程内创建应用，显式注入测试组件。域名 docs.example.org 只作精确的 subdomain 授权值和资产标识。快照地址只是固定标签。不得执行 DNS 查询、HTTP 外连、LLM 请求或工具进程。模拟记录必须带 mock 来源，候选项保持未确认和未验证。

| 文档 | 输入 | 独立断言 |
|---|---|---|
| sample-a | title=示例甲 | title_present 为真，产生一条事实及资产锚点，无候选和快照 |
| sample-b | title= | title_present 为假，产生一条事实、一个候选节点和业务项、一份任务快照、一个绑定以及相应活动 |
| 仅并发用 sample-c | title=示例丙 | 复用正常文档规则，拥有独立 Intent 和 Fact。不可沿用 A 的业务编号 |

正常双文档完成后应有一个探索、七个节点、五条边和三个锚点。节点含起始事实、开放目标、两个 done Intent、两条合成事实和一个 candidate。边含两条 spawns、两条 yields 及一条 derived_from。两个文档指向同一任务内的子域名资产。已确认工作和核对记录各为 2。任务 completed，探索与目标 open，候选项 unconfirmed 且 unverified。编号由数据库产生，测试按关系比对，不依赖从 1 开始或并发写入顺序。

### 8.2 可控时序

**建议。** 测试夹具提供进入信号和单独的放行信号，记录角色、任务号、运行号、调用号、工作号或回合号、线程与单调时间。跨线程使用线程安全事件或事件循环的线程安全投递。阻塞测试线程的等待不能放在 Engine 事件循环里。所有等待有防挂上限，失败后在清理分支释放全部屏障。禁止靠增加休眠或放宽断言通过用例。

| 同步点 | 如何固定 | 对照证据 |
|---|---|---|
| S0 创建后未放行 | 工厂构造完、启动事务尚未确认 | Agent 调用次数为零、没有模拟节点，记录 gate 状态 |
| S1 目标提交后 | Planner 按脚本先等待，确认 waiting_for_wake 已设置 | 独立读回 Goal，观察 wake 返回与消费次数 |
| S2 工作已准入 | 按工作号阻塞在业务事务外 | 活跃与峰值、工作映射和线程身份。至少两项到达后才释放其中一个 |
| S3 最后业务写入后 | 在真实绑定返回后、提交前设置故障注入点 | 仅测试暂时持锁。另一条连接做普通只读观察，不等待需要同一任务锁的控制完成才放行 |
| S4 提交后回执前 | 数据库线程返回，暂缓交回 CheckResult | 对照已提交的 Intent 和引擎确认计数，区分迟到回执与重复写入 |
| S5 已收到取消 | 清理分支分别记录协程取消、同步线程退出和最终释放 | 核对控制命令、停止待确认、两个活动引用及观察线程 |
| S6 会话控制前后 | 在取得占用后、控制提交前、已派发后分别阻塞 | 检查取消、运行号复核、占用释放与任务真实状态 |
| S7 结算边界 | 在提交前抛错，另一次在实际提交成功后模拟确认丢失 | 使用新连接核对任务、运行和生命周期活动，禁止重复成功记录 |

### 8.3 验收矩阵

以下全是**建议验收条件**。有现成测试基础的项仍需按 2.0 方案重新执行。

| 用例 | 条件与动作 | 必须观察到的结果 |
|---|---|---|
| A01 启动 | S0 分别放行、回滚、撤销授权 | 放行前不写业务。只有确认启动且授权有效才调用 Goals。失败不能泄漏运行名额 |
| A02 目标 | S1 暂停、恢复并再次通知。附加另一条同名目标 | 同一运行只初始化一次。计划只引用本次返回的目标编号 |
| A03 计划契约 | 分别返回 None、空元组、合法批次、负数、布尔、重复编号。注入第二条边失败 | 等待和零批次行为不同。非法结果不分发。边失败回滚整批计划，已提交 Goal 保留 |
| A04 通知 | S1 合并唤醒，发布后再通知，接受后立即停止 | 有效窗口只保留一份待处理信号。停止可阻止消费。已发布后不产生额外批次 |
| A05 并发 | 两个 Worker 处理三份文档。S2 让前两项进入，逆序放行 | 同一实例峰值恰为 2。第三项在空位出现前不能进入。每次返回编号、事实和样本一一对应 |
| A06 暂停 | S2 分别在暂停确认前释放、保持阻塞至暂停超时，并注入恢复提交失败 | 普通暂停不强杀已进入工作。未确认时撤销或复核，恢复回滚不得开放新工作。暂停时间不消耗预算 |
| A07 授权与时间 | 准入时撤销授权、使校验异常、传入已耗尽预算 | 未确认的工作不放行，分别验证撤销、不可确认和超时的真实结算。主机标签和已有资产不能替代授权 |
| A08 单文档回滚 | 单 Worker 顺序处理 A、B，在 B 的 S3 抛错或发起取消 | A 保留，B 恢复 open，B 的事实、锚点、候选、快照、绑定和对应活动均未提交 |
| A09 取消和迟到回执 | S4 停止，S5 延迟清理，尝试启动下一任务 | 数据已提交的记录保留。结束后的回执不得追加统计。实际退出前拒绝新运行 |
| A10 异常 | 各角色分别抛错，Worker 另返回错号、错误来源、负数量，清理时再注入异常 | 执行组件错误由引擎观察并结算，非法回执不入账。Main 错误只终止回合。没有未观察后台异常 |
| A11 跨任务 | A 结束再启动 B，向 A 发旧通知、旧写回和旧会话控制 | B 不受影响。全局资产可以共享，事实、证据、活动、工作映射和回合严格按归属读取 |
| A12 只读会话 | 直接创建 Main，查询创建态、暂停态、终态及已删除任务。跨分段并发提交 | 可见数据按字段白名单返回，不引起启动或写入。已删除不可见，同任务第二轮忙碌 |
| A13 会话取消 | S6 发旧回合取消、当前取消、重复取消，分别在派发前后进行 | 旧请求无效。派发前取消无任务副作用，派发后保留复核责任。结束回执恰好一次，随后可复用 |
| A14 控制竞态 | 只读用户请求控制，或在校验和派发间更换运行。另测 Future 派发前撤销和已开始后超时 | 无权限或错运行拒绝。已开始的未知结果不得自动重发。若缺乏锁内前置条件，本项保持未通过 |
| A15 结算 | S7 注入回滚及确认丢失，让主动停止与自然完成竞争 | 任务与运行状态组合合法，只有一次有效终态结算。审计同时保留请求意图和实际结果所需信息 |
| A16 释放 | 正常结束、超时、失败、关闭各走一次。比较执行前后连接、线程、回合和循环集合 | 两层运行引用清空，观察线程退出，无遗留 Worker、定时器、会话占用、未取回异常或被借用连接。再次创建任务能够运行 |

### 8.4 现有用例如何复用

| 已有源码 | 适合复用的验证 | 仍须新增 |
|---|---|---|
| [pentora/engine/tests/test_business.py:35-106](../../../engine/tests/test_business.py#L35-L106) | 双任务、暂停恢复、关系读回与终态保护 | 同名目标、超过并发容量的独立工作、逐项退出顺序 |
| [pentora/engine/tests/test_business.py:107-177](../../../engine/tests/test_business.py#L107-L177) | 绑定异常、范围不符、写入前停止、绑定中取消 | 提交后回执前窗口、线程退出与调用退出分别记录 |
| [pentora/engine/tests/freeze_probes.py:155-222](../../../engine/tests/freeze_probes.py#L155-L222)、[pentora/engine/tests/freeze_probes.py:473-560](../../../engine/tests/freeze_probes.py#L473-L560) | 通知、旧运行、授权、控制调用结果未知 | 与完整业务写入和 Main 控制组合 |
| [pentora/engine/tests/test_integration.py:97-165](../../../engine/tests/test_integration.py#L97-L165)、[pentora/engine/tests/test_integration.py:177-275](../../../engine/tests/test_integration.py#L177-L275) | 提交确认、计时、结算重试、停止竞争和暂停补偿 | 复用同一测试环境验证 S7 与会话退出 |

**无前端验收路径。** 通过应用生命周期夹具准备公共服务和隔离测试库，直接调用 TaskService 创建及启动任务。调用者在自己的测试事件循环构造 Main，先提交查询，再等待或取消回合。首轮占用期间验证第二次提交被拒绝。待首轮释放后受理新回合，用旧回合号验证取消隔离。控制路径通过任务服务执行，从另一连接读回状态与审计。最后关闭 Main、退出应用上下文、核对资源并销毁临时库。所有协程控制、图写入与结算均使用真实模块，测试替身只提供确定输入、同步和故障。

## 9. Review 与开发顺序

1. **可直接保留。** 三组件协议、四参数工厂、TaskManager 单运行约束、任务计时、运行级写回事务、双图状态校验和模拟统计。无需新建 AgentManager、调度层或修改数据库版本。
2. **建议先完成。** 把现有业务 Mock 的隐式目标引用与工作映射约定明确为只读交付，增加单调用同步与退出观测，优先验收 A01 至 A11、A15 和 A16 的执行部分。
3. **单独评审。** 确认 Main 的本地可信身份、任务级占用、无前端查询及取消规则。控制入口增加锁内运行归属校验前保持只读。完成 A12 至 A14 及跨模块回归后，再决定是否冻结四类接口。
4. **延期。** 真实推理、外部工具、自动测试、多轮自主规划、Agent 主动领取、心跳、租约、过期重新派发、自动恢复、跨进程精确去重及完整会话存储。数据库中已有的预留字段不构成运行能力。

**本轮交付结论。** 这是一份设计及验证计划。已有三组件和业务级联调作为开发基线。MainAgent 与 MockAgent 2.0 的新增行为尚未实现，本轮没有执行功能验收。
