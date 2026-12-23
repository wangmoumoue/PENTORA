# PENTORA Agent 架构适配建议

[ARTEX 总览](ARTEX_Agent协作架构总览.md) · [Goals](../goals/ARTEX_GoalsAgent源码剖析.md) · [Planner](../planner/ARTEX_PlannerAgent源码剖析.md) · [Worker](../worker/ARTEX_WorkerAgent源码剖析.md) · [Main](../main/ARTEX_MainAgent源码剖析.md)

**建议先冻结运行控制边界，再验证四个角色的输入和输出。** 保留现有三个执行组件的 Python 协议。Main 作为面向用户的独立回合入口，先在测试装配中验证。下文“现状”指当前源码，“建议”和“验收条件”均指下一阶段设计，本轮没有实现或运行新用例。

## 一、Python 必须保持的现状

| 现有边界 | 源码证据与含义 |
|---|---|
| 应用和运行 | [pentora/server/app.py:37-55](../../../server/app.py#L37-L55) 创建共享服务，[pentora/server/engine.py:76-98](../../../server/engine.py#L76-L98) 的 assemble_engine 组装 Engine 和 TaskManager。runtime_factory 按 task_id、exploration_id、run_id、runtime_config 创建控制器和 TaskRuntime。agent_factory 仍只收到任务号、运行号、探索服务、资产服务 |
| 启动与结算 | [pentora/tasks/service.py:171-226](../../../tasks/service.py#L171-L226) 先准备运行，再提交并同步预算。[pentora/server/engine.py:21-50](../../../server/engine.py#L21-L50) 封装延迟启动和跨线程控制。[pentora/engine/runtime.py:112-131](../../../engine/runtime.py#L112-L131) 在首次生效时才发送 start 并开放 gate。工厂构造阶段不能写业务记录 |
| 线程和协程 | [pentora/engine/engine.py:27-60](../../../engine/engine.py#L27-L60) 控制活动运行。[pentora/engine/runtime.py:55-94](../../../engine/runtime.py#L55-L94) 在运行线程内用 asyncio 驱动一个 Planner 和配置数量的 Worker 协程。Goals 由 Planner 调用。未注入组件时等待结束，见 [pentora/engine/runtime.py:195-205](../../../engine/runtime.py#L195-L205) |
| 时间和授权 | [pentora/tasks/runtime.py:130-153](../../../tasks/runtime.py#L130-L153) 的 TaskRuntime 提供本次运行时钟。[pentora/engine/runtime.py:112-131](../../../engine/runtime.py#L112-L131) 依据传入采样点和剩余时长设置超时。[pentora/engine/runtime.py:171-193](../../../engine/runtime.py#L171-L193) 在准入时复查授权和暂停代次，查询异常进入 failed，授权失效进入 stopped |
| 事务 | [pentora/tasks/service.py:52-62](../../../tasks/service.py#L52-L62) 的 run_transaction 锁定任务并核对状态、运行号、原许可和约束。[pentora/graphs/exploration/service.py:134-142](../../../graphs/exploration/service.py#L134-L142)、[pentora/graphs/exploration/service.py:168-171](../../../graphs/exploration/service.py#L168-L171)、[pentora/graphs/exploration/service.py:307-310](../../../graphs/exploration/service.py#L307-L310) 与 [pentora/graphs/asset/service.py:83-91](../../../graphs/asset/service.py#L83-L91) 可沿用同一连接。候选创建、导入和绑定见 [pentora/findings/service.py:34-53](../../../findings/service.py#L34-L53)、[pentora/findings/service.py:129-157](../../../findings/service.py#L129-L157) |
| 清理 | [pentora/tasks/manager.py:82-112](../../../tasks/manager.py#L82-L112) 的观察线程等待退出再复核，[pentora/tasks/service.py:255-275](../../../tasks/service.py#L255-L275)、[pentora/tasks/service.py:289-332](../../../tasks/service.py#L289-L332) 负责结果协调。[pentora/engine/engine.py:133-169](../../../engine/engine.py#L133-L169) 区分请求停止、等待和释放。Agent 不应改写活动运行引用或直接结算任务 |

## 二、角色契约与实例作用域

### Goals　每个新运行一个初始化入口

- **现状。** [pentora/engine/models.py:37-38](../../../engine/models.py#L37-L38) 的 goals() 异步返回文本元组。[pentora/engine/runtime.py:195-219](../../../engine/runtime.py#L195-L219) 在本运行第一次事件调用，之后复用。[pentora/engine/tests/mocks/documents.py:50-59](../../../engine/tests/mocks/documents.py#L50-L59) 把目标写入探索图，再把 goal_id 留在本次组件上。
- **建议。** 工厂绑定只读任务与运行身份、实际业务服务及合成样本。初始化只在 gate 放行后开始。内层产出应能按任务号、探索号、运行号、目标节点号、文本、来源追溯。先由测试用例读回核对，继续给 Engine 返回原文本元组。不要用同名目标、列表顺序或全图差集推断身份。
- **状态边界。** 同一 run 的 wake 与暂停恢复不重复写入。新 run 是否继承旧开放目标要作为显式策略，当前文档夹具按运行新建，不承诺跨进程幂等。失败交给运行循环，不能自行将任务设为 failed。ARTEX 参考 [agent/goals.go:235-271](../../../../../../ARTEX/agent/goals.go#L235-L271)、[server/goals.go:49-88](../../../../../../ARTEX/server/goals.go#L49-L88)。

### Planner　一个运行一个对象，每次事件一次调用

- **现状。** [pentora/engine/models.py:22-28](../../../engine/models.py#L22-L28)、[pentora/engine/models.py:41-44](../../../engine/models.py#L41-L44) 的 EngineEvent 含 run_id、start 或 wake、可选 work_id、单调时间。plan 接收事件和目标文本元组。[pentora/engine/runtime.py:212-232](../../../engine/runtime.py#L212-L232) 中 None 进入等待，空元组结束空批次，正整数唯一元组进入单批次。已分发后等待 jobs.join 并结束，不再规划。
- **建议。** 保留这三个返回分支。用预设脚本明确本轮目标编号、等待原因和已提交 Intent 编号，供测试读回。计划写入与连边在同一事务，提交前不发布编号。禁止把空批次、无错误、计数达到预期转为 Goal.met。未来如果有独立的目标评估需求，再单独设计判断结果。
- **与 ARTEX 的差异。** [agent/planner_progress.go:101-160](../../../../../../ARTEX/agent/planner_progress.go#L101-L160) 返回 met、reason、err。不能把其中 false 直接翻译成 Python 的 None。ARTEX 有新的持久化工作时也可以返回 false。Python 的 None 要求后续有明确唤醒方。

### Worker　每个运行共享一个实例，每次调用单独保存工作状态

- **现状。** [pentora/engine/models.py:30-55](../../../engine/models.py#L30-L55) 的 check(work_id) 返回 CheckResult。[pentora/engine/runtime.py:234-260](../../../engine/runtime.py#L234-L260) 串行进行短准入检查，独立协程可并发进入同一 worker。回执须匹配原 work_id、mock 来源和非负整数 records。业务场景使用 Intent 主键，见 [pentora/engine/tests/mocks/documents.py:62-77](../../../engine/tests/mocks/documents.py#L62-L77)、[pentora/engine/tests/mocks/documents.py:98-119](../../../engine/tests/mocks/documents.py#L98-L119)。
- **建议。** 文档映射在发布批次后只读。每次调用的工作号、结果、异常和连接都局部持有。依赖或观测计数跨线程共享时明确同步，不能把当前 Intent、当前连接、最近错误放在共享实例单一字段。继续让 EngineRuntime 管理活动工作。业务回执可通过 Intent 查到事实、锚点、候选和证据编号。不要为汇总统计建立第二份事实来源。
- **失败边界。** 一份文档一个事务，提交后才返回 CheckResult。取消同步数据库操作时需要在提交前复查取消，异步等待结束不代表数据库线程已退出。已提交但未确认的结果先读回，再决定是否允许重试。参考 [pentora/engine/tests/mocks/documents.py:25-41](../../../engine/tests/mocks/documents.py#L25-L41)、[server/engine.go:1710-1741](../../../../../../ARTEX/server/engine.go#L1710-L1741)。

### Main　任务会话与执行批次分开

- **现状。** [pentora/engine/models.py:51-55](../../../engine/models.py#L51-L55) 的 Components 只有三个角色。[pentora/graphs/exploration/service.py:228-241](../../../graphs/exploration/service.py#L228-L241) 和 [pentora/graphs/exploration/store.py:424-437](../../../graphs/exploration/store.py#L424-L437) 提供人工备注和会话分段。仅凭分段表无法获得完整的用户回合、并发占用和取消协议。
- **建议接口。** 先用测试夹具显式注入 MockMainAgent。按任务绑定服务，每次 chat 接收任务号、分段号、唯一请求号、合成消息及可选的预期运行号。只允许预定义文档状态查询、复核备注和明确的控制请求。回复带请求号、分段、来源、文本、处理状态和可选控制结果。区分已受理、执行完成、忙碌、被取消、错误、控制结果待确认。等待请求返回后仍需观察实际结束。
- **控制边界。** 同一任务同时最多一轮，不同分段不能绕过占用。先登记再执行，在 finally 释放。停止会话只取消该回合。任务级暂停、恢复和停止仍由 TaskService.control 重新校验。只读会话不占 Engine 唯一运行名额，带运行号的旧控制请求不得作用于新批次。是否允许暂停后继续只读交流由产品确认。首轮建议暂停后拒绝任何改变业务状态的会话请求。
- **暂缓。** 会话自动重放、异步消息排队和跨进程会话恢复均不纳入本轮设计验证。ARTEX 参考 [server/server.go:5148-5219](../../../../../../ARTEX/server/server.go#L5148-L5219)、[server/server.go:5268-5284](../../../../../../ARTEX/server/server.go#L5268-L5284)、[agent/mainagent.go:205-247](../../../../../../ARTEX/agent/mainagent.go#L205-L247)。

## 三、需要保留、简化和暂缓的机制

| 决定 | 理由 |
|---|---|
| 保留依赖注入、共享业务服务、唯一活动运行、提交后放行及旧运行隔离 | 避免新 Agent 绕过现有授权、预算、历史保护和持久化结算。任务与发现项服务可继续通过测试工厂闭包提供，见 [pentora/engine/tests/test_business.py:19-27](../../../engine/tests/test_business.py#L19-L27) |
| 保留 Python 暂停语义 | [pentora/engine/runtime.py:133-153](../../../engine/runtime.py#L133-L153) 普通暂停先关闭新准入，等活跃工作与规划到达边界。ARTEX 的 [server/engine.go:284-291](../../../../../../ARTEX/server/engine.go#L284-L291) 会取消执行上下文。不要为模仿 ARTEX 改变已经验收的控制语义 |
| 简化通知与进度 | [pentora/engine/runtime.py:155-161](../../../engine/runtime.py#L155-L161) 只在已提交、已放行且等待 wake 时接受，已有待处理事件时合并。返回 true 表示接受或合并，之后仍可能停止。无需引入持久事件总线 |
| 暂缓多任务排队、动态领取、独立工作入口、过期重新派发、心跳、最终轮、后台压缩及自主规划 | 它们需要额外的所有权、恢复、预算和退出协议。固定文档场景只需确定性输入和一次批次 |

## 四、下一阶段 Mock 验证方案

**固定场景。** 沿用 [pentora/engine/tests/mocks/documents.py:15-23](../../../engine/tests/mocks/documents.py#L15-L23) 的两个本地合成样本。sample-a 标题存在，sample-b 标题为空。后者只生成合成候选和合成快照。域名与 URL 仅作元数据。显式注入 Mock，真实使用 TaskService、双图服务、FindingService、Engine、临时 PostgreSQL。没有网络、真实模型或外部执行。需要超过并发上限的用例可复制标题存在的文档并赋不同样本号。

**观测办法。** 用两阶段事件或屏障分别固定进入与允许返回，跨线程使用线程安全通知。记录 task_id、run_id、角色、调用序号、Intent 或消息编号、进入与退出事件、当前并发数和提交结果。用独立服务连接读回已提交数据。等待超时仅用作测试防挂保护，禁止用延长 sleep 证明先后关系。

| 编号 | 固定触发点 | 通过条件 |
|---|---|---|
| M01 | 工厂已创建，启动提交前阻塞，再分别提交与回滚 | 提交前没有 Agent 写入。成功只调用一次 Goals。回滚不留下该运行的目标或工作 |
| M02 | Goals 已提交，Planner 返回 None。暂停、恢复后发送 wake | 同一运行号和目标编号。暂停期间拒绝 wake，恢复后可接受，无重复目标 |
| M03 | 依次模拟等待、空批次、合法批次、重复编号、布尔值冒充整数 | 前三种语义分别可观察。非法编号使运行失败，未向 Worker 发布不合法批次 |
| M04 | 两个 Worker，三份文档，前两项分别停在等待点 | 峰值恰为 2，释放其中一项后第三项才能进入。同一实例各次调用的事实、锚点和编号无交叉 |
| M05 | 在等待窗口内合并通知，另在已分发、已结束及旧运行上通知 | 合并时只消费一项待处理事件。不能要求每次 true 都触发新轮。其余窗口不能产生新工作 |
| M06 | 在授权复核、正在规划、核对中分别请求暂停或停止 | 暂停不再放行新工作，恢复重新校验。授权撤销或无法确认时停止放行。必须等清理完成才复用名额 |
| M07 | 分别使 Goals、Planner、Worker 抛错，再返回错误来源、负数或不匹配的回执 | 错误可由运行层观察，归类后失败结算。错误回执不增加完成数，日志和活动不泄露原始异常内容 |
| M08 | 固定单 Worker，第二份文档绑定后提交前抛错或取消 | 第二份事实、锚点、候选、快照、绑定及活动一起回滚，第一份仍可读。原计划仍有第二条 open 工作 |
| M09 | 在业务提交后、回执到达前停止，另注入任务结算提交确认丢失 | 分别核对真实持久记录和引擎计数。不能回滚已提交事实，不重复提交已成功的结算，不提前释放 |
| M10 | 同任务跨分段并发提交两轮聊天，再取消首轮 | 第二轮得到忙碌结果。取消受理时仍可处于清理中。完成回调只触发一次，之后才能接受下一轮。停止聊天不停止任务 |
| M11 | 运行 A 完成再启动 B，投递 A 的通知、工作回执和会话控制 | B 不受影响。合成全局资产可复用，节点、证据、分段和控制结果按归属隔离 |
| M12 | 控制回调分别在派发前、开始后阻塞，延迟释放数据库线程 | 区分派发前撤销、ControlUnknown 和已完成回执。线程、协程、连接、计时器和活动引用均回收后才通过 |
| M13 | 正常批次结束后读回任务、探索、Goal 和候选项，再尝试终态修改 | 任务 completed，探索与 Goal 保持 open，候选保持 unconfirmed、unverified。受保护写入失败，不能推导人工复核结论 |

**现有验证基础。** [pentora/engine/tests/test_business.py:35-106](../../../engine/tests/test_business.py#L35-L106) 覆盖两任务、暂停恢复及数据链，[pentora/engine/tests/test_business.py:107-176](../../../engine/tests/test_business.py#L107-L176) 覆盖故障、授权和取消。控制结果的参考实现见 [pentora/engine/engine.py:61-82](../../../engine/engine.py#L61-L82)、[pentora/engine/engine.py:124-131](../../../engine/engine.py#L124-L131)。本表描述建议的验收条件，未将已有测试名称当作所有分支通过的证据。

**建议的冻结条件。** 先验证 M01 至 M09 和 M11 至 M13 中现有三组件可执行的部分。加入独立 Main 会话夹具后再完成 M10 和跨回合控制验证。每项保留触发时序、运行结果、持久化读回及退出证据。只有四类接口均可在固定合成输入下独立替换、失败可解释、资源可回收，才考虑冻结下一阶段契约。
