# 引擎缺陷修复与MVP验收报告

2026-12-18 · PENTORA · 数据库版本 33 · 单进程、本地模拟执行阶段

**验收通过，冻结当前本地模拟阶段的核心架构和接口。** 原审查报告的 7 个失败用例所对应的 E1—E5 均已验证修复。E6、E7 已明确控制与通知契约，E8 保留可识别的开发等待模式，E9 明确了控制器字段，状态快照仍只用于观测。没有发现需要在本阶段继续阻断冻结的问题。

依据 [独立专项审查与冻结评估](引擎独立专项审查与冻结评估.md)、[v0.2 设计](PENTORA引擎架构设计-v0.2.md)、[架构与调用链](引擎架构设计与调用链.md)。以下行号对应本轮结束时的工作树。原审查文档保留修复前的故障现场。

## 1. 修改范围

| 文件 | 本轮职责 |
|---|---|
| [engine/engine.py](../engine.py)、[包导出](../__init__.py) | 接收授权回调和预算采样时刻，区分普通暂停与强制冻结，公开 ControlUnknown，补充状态观测 |
| [engine/runtime.py](../runtime.py) | 准入前检查、暂停代次、结束优先、单调截止点和单批次唤醒规则 |
| [server/app.py](../../server/app.py)、[server/engine.py](../../server/engine.py) | 共享任务仓储，按运行注入复核函数，适配器跟踪控制操作实际结束 |
| [tasks/service.py](../../tasks/service.py)、[tasks/runtime.py](../../tasks/runtime.py)、[tasks/manager.py](../../tasks/manager.py) | 加锁复验、授权失效处理、统一预算交付、声明控制器字段、区分等待实际退出与重试结算 |
| [冻结回归](../tests/freeze_probes.py)、[原循环测试](../tests/test_engine.py#L69)、[pytest.ini](../../../pytest.ini) | 将缺陷性质纳入默认收集，覆盖新通知契约与异常边界 |

保留每个应用一个 Engine、唯一活动 EngineRuntime、一个 Planner 与多个 Worker 协程、EngineControl 及原有服务装配。没有增加管理对象、调度框架、数据库表、字段、迁移或图服务接口。引擎不直接执行 SQL。服务的公开 HTTP 路由没有改变。

## 2. 原探针复跑与默认收集

原始 18 项探针在完成第一轮业务修改后原样运行，16 项通过。另两项逐一核对如下。

- 原通知观察用例要求批次确定后两次 notify 都返回 true，且保留一条不消费的 wake。本轮明确拒绝此类请求，原断言与新契约互斥。原循环用例和冻结用例改为两次均返回 false、队列无积压，并另测真正等待时接受一次 wake 及实际消费。保留工作数量、暂停时序和 Planner 调用次数检查。
- 原查询不可用探针打印 engine.active_runtime.state 时，失败收尾已经释放运行对象，诊断代码访问空引用。改为断言线程、观察者均已退出，运行引用已清空，结算为 failed 且原因可追踪。保留第四项不得执行的断言。

取消路径从空批次扩展到 None、空元组和非空元组。另增提交后撤销、可消费唤醒、观察线程无法介入期间撤销、跨线程双重超时四项。慢取消用例使用真实观察线程四次 join 的同步信号替代固定等待，要求没有消耗结算重试，下一任务启动必须返回 200。最终 24 项均进入默认回归，未设置跳过或预期失败。

## 3. 缺陷与验收证据

### E1　启动和恢复授权失效　高，已修复

原来准备连接释放后，最终提交只比较任务状态和批次编号。范围删除不会改变这两个字段。[TaskService._commit](../../tasks/service.py#L213) 现在在同一事务内重新锁定任务，对将要进入 running 的批次重新读取批准范围、约束和模型配置，核对当前运行与原配置。启动事务或恢复事务失败时沿用原复核路径，未确认的工作不放行。

[服务装配](../../server/engine.py#L76) 为组件准入提供真实仓储复核。目标、规划与每项核对前检查任务、探索、批次、运行状态、原批准范围及约束。数据库调用使用独立短连接，在线程池执行。准入等待跨过暂停代次时重新核实。Worker 仅串行完成短准入检查，模拟核对仍可并发。

[提交前撤销](../tests/freeze_probes.py#L52) 两个分支均返回 403，启动保持 created，恢复保持 paused，Worker 调用为空。[提交后、gate 放行前撤销](../tests/freeze_probes.py#L473) 也未执行规划或核对，任务以 authorization revoked 停止。三项通过。

### E2　强制停工与人工暂停　高，已修复

原授权失效处理先请求普通暂停，等待失败时 undo 会重新开放入口，后续停止无法执行。现在 [任务复核](../../tasks/service.py#L276) 在确认撤销后直接停止。无法确认授权时调用 [freeze](../engine.py#L88)，不进入人工暂停的撤销分支。空闲时保持冻结，复核通过才恢复；存在未完成调用时请求取消并按失败收尾。组件准入查询失败同样拒绝执行。停止、失败原因进入既有结算与审计事务。

[运行中撤销](../tests/freeze_probes.py#L23) 时三项已经进入核对，第四项未执行，最终 stopped。[查询失败](../tests/freeze_probes.py#L443) 时第四项未执行，最终 failed，原因 authorization unavailable。[阻止观察线程进入命令区](../tests/freeze_probes.py#L511) 后，独立工作准入仍能挡住第四项。原人工暂停超时、授权查询暂时失败后的空闲恢复用例继续通过。

### E3　协程消化取消后永久等待　高，已修复

原 Planner 收到取消后若正常返回，会再次等待已经关闭的 gate，导致收尾协程长时间等待 gather。[结束检查与准入](../runtime.py#L163) 在入口等待前后、组件返回后优先处理结束标记。目标与规划之间重新准入，已结束的运行不能继续派发。

[取消返回探针](../tests/freeze_probes.py#L93) 的 None、空元组、非空元组三种分支均在一次停止后确认线程退出。原清理异常用例继续验证 cleanup_failed 下拒绝复用名额。没有通过提前移除运行引用使测试通过。

### E4　慢取消耗尽结算重试　高，已修复

原观察线程把同一运行仍未退出当作连续结算失败，观察者可能早于执行线程退出。[TaskManager.observe](../../tasks/manager.py#L82) 对 stop_pending 且线程仍存活的情况继续限时等待，不重复派发停止，不计入数据库失败次数。线程实际退出后再核对批次、读取结果、提交终态并释放两层引用。

[延迟取消](../tests/freeze_probes.py#L236) 跨越四次观察周期，执行期间始终占位，实际退出后无需人工 reconcile 即为 stopped，原 operator 原因保留。重复停止返回 409，任务 B 启动返回 200。原数据库结算重试、删除回滚、旧批次隔离用例均通过。真实结算持续失败仍沿用原有有限重试及内部复核机制。

### E5　相对剩余时长交付延迟　中，已修复

原相对时长在任务层采样，到达事件循环后才从头计时。[TaskService._sync_budget](../../tasks/service.py#L105) 现在同时传递单调采样点和剩余时长。[EngineRuntime.activate](../runtime.py#L112) 据此计算本次单调截止点，扣除控制线程和事件循环的排队时间。过期直接进入 timeout，准入及组件返回时再次检查。任务层继续负责 UTC 投影、暂停时间及持久化截止时间。

[延迟交付](../tests/freeze_probes.py#L129) 在真实截止时间后才向执行器交付约一秒的旧预算，Worker 调用为空，终态 timeout。[单调时钟投影](../tests/freeze_probes.py#L366) 验证暂停 30 秒后截止时间对应顺延、剩余量一致、正常停止的任务及运行结束时间一致。原墙钟前跳与回拨用例均通过。

### E6　控制超时的实际结果　中，契约已明确

[Engine._call](../engine.py#L61) 对尚未调度且成功撤回的回调报告 TimeoutError。回调已完成就读取实际结果或传播异常；已启动但未确认时抛出 ControlUnknown，携带 Future。[EngineControl._invoke](../../server/engine.py#L25) 等待该 Future 实际结束，并将未确认情况交回任务层复核。外层确认超时仍保留 operation 句柄，防止同一运行重叠控制。

[未调度](../tests/freeze_probes.py#L173)、[已开始](../tests/freeze_probes.py#L280)、[外层迟到](../tests/freeze_probes.py#L310)、[内外层同时超时](../tests/freeze_probes.py#L528) 均通过。直接调用 Engine 的调用方须区分 ControlUnknown 与已撤回，不能将超时一概解释为没有执行。

### E7　单批次通知　中，契约已统一

[EngineRuntime.wake](../runtime.py#L155) 仅在 Planner 返回 None、明确等待下一次通知、入口开放且运行有效时接受 wake。同一等待阶段允许合并。已确定批次、暂停、未放行、过期批次和无组件路径拒绝通知。true 表示该等待阶段接受或合并，不承诺后续取消时仍能消费。

[批次确定后重复通知](../tests/freeze_probes.py#L155) 两次均为 false，积压为零。[显式等待路径](../tests/freeze_probes.py#L495) 观测到 start、wake 各一次，完成两项工作。未引入新的自主规划轮次。

### E8、E9　开发等待与运行观测　低，保留约定并轻量修正

[内部状态](../engine.py#L151) 增加 waiting_for_components、waiting_for_wake。没有 agent_factory 且没有时限时，默认应用仍保留唯一运行名额，需手动停止或关闭服务。[空闲占位测试](../tests/freeze_probes.py#L222) 通过。生产装配不加载测试替身。

[RunControl](../../tasks/runtime.py#L21) 显式声明 summary、stop_pending、freeze 与带采样点的 sync_budget，旧测试替身同步适配。get_status 仍为即时观察，跨线程字段不构成原子快照。结算必须依据运行号、实际退出及持久化事务。

## 4. 最终实测结果

本地独立 PostgreSQL 16.2 集群仅监听临时目录 Unix 套接字。通过 PENTORA_TEST_PG_DSN 指向该集群，每套测试由原夹具创建和销毁临时数据库。仅使用合成数据、本地 Mock 和保留的无组件或旧执行器测试路径，没有连接真实模型、外部目标或工具。专项结果包含于全量，不相加。

| 执行范围 | 通过 | 失败 | 耗时 |
|---|---:|---:|---:|
| pentora/engine/tests/freeze_probes.py | 24 | 0 | 5.77 秒 |
| pentora/engine/tests | 50 | 0 | 10.21 秒 |
| pentora/tasks/test | 38 | 0 | 9.04 秒 |
| pentora/graphs/asset/test | 49 | 0 | 5.45 秒 |
| pentora/graphs/exploration/test | 39 | 0 | 3.48 秒 |
| 项目默认全量 | 184 | 0 | 35.17 秒 |

复跑时须显式导出指向本地临时集群的 PENTORA_TEST_PG_DSN。进入项目根目录后执行以下命令。

~~~bash
: "${PENTORA_TEST_PG_DSN:?请先设置隔离测试库连接串}"
.venv/bin/python -m pytest -q -s pentora/engine/tests/freeze_probes.py
.venv/bin/python -m pytest -q pentora/engine/tests
.venv/bin/python -m pytest -q pentora/tasks/test
.venv/bin/python -m pytest -q pentora/graphs/asset/test
.venv/bin/python -m pytest -q pentora/graphs/exploration/test
.venv/bin/python -m pytest -q
~~~

## 5. 冻结边界与剩余技术债务

- 冻结范围为当前单应用内的对象分工、服务装配、单活动批次、本地模拟组件调用、控制确认、预算同步、单批通知与审计结算契约。这里的冻结是本轮验收结论，未创建发布标签。
- 组件准入复核和业务调用之间没有跨系统原子事务。撤销不能追回已经开始的调用。新检查增加短连接开销，当前只评估本地合成工作，未评估真实外部副作用。
- 不响应取消的阻塞代码无法被 Python 协程强制终止。实际资源未退场时保留名额。数据库长期不可用、清理报错仍需人工诊断。重启后不能恢复原单调时钟，也没有自动重放。
- 任务详情的 completed 和模拟记录数仅反映本阶段执行结果。mock 来源用于区分测试数据，不能证明真实漏洞、证据或检查覆盖程度。双图沿用原事务和终态保护。
- 真实 Agent 推理、工具执行、多轮自主规划、自动领取、过期派发、多任务调度与自动恢复均未实现，均不在验收结论内。
