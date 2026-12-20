# PENTORA 业务级 Mock 联调与验收报告

2026-12-20 · 本地 PostgreSQL 16.2 · 数据库结构版本 33

## 一、验收范围与判定依据

本轮验证一项具体能力。给定预先授权的合成文档任务，三个 Mock 组件能否通过现有服务留下可追溯的目标、工作、事实、资产、候选项和证据，并在正常结束或发生异常后正确交还运行名额。

验收分开看三个结果。任务显示 completed 表示引擎完成一个批次。探索及 Goal 保持 open，表示尚未作出目标达成判断。候选项为 unconfirmed、unverified，表示没有人工复核结论。合成事实的 confirmed 仅表示核对了固定样本文本。所有数据仅供本地测试，不能用来证明存在漏洞、真实流量或安全检查覆盖率。

## 二、对象与接口变化

| 文件及对象 | 修改原因和实际职责 |
|---|---|
| [原有三个 Mock](../pentora/engine/tests/mocks/__init__.py) | 保留原有轻量场景。将 Worker 具体处理提取为 process，check 统一管理等待、并发计数、异常、取消和退出 |
| [document_scenario](../pentora/engine/tests/mocks/documents.py) | 每次装配生成独立的 Goals、Planner、Worker 和本批工作映射。复用原模拟组件，固定两个样本，不读取外部文档 |
| [TaskService](../pentora/tasks/service.py) | 新增 run_transaction。锁定任务，检查 running、当前 run_id 和本地运行实例，复核原批准范围仍有效且约束未变。向内部调用方提供事务连接和原配置 |
| [ExplorationService](../pentora/graphs/exploration/service.py) | create_node、add_edge、update_node 可通过关键字 conn 复用外层事务。保留任务可写性、归属、状态迁移和锚点校验。同步候选节点时区分 mock 和 manual |
| [AssetService](../pentora/graphs/asset/service.py) | 单条 ingest 支持同一事务，沿用资产去重、归属和任务关联规则。关联不新增授权或审批 |
| [发现项请求模型](../pentora/findings/models.py)、[FindingService](../pentora/findings/service.py)、[证据路由](../pentora/server/evidence.py) | 将 EvidenceWrite 和快照登记从路由移至业务模块。create、import_evidence、bind_evidence 可复用连接。内部创建的 synthetic 标记写入 worker，HTTP 创建仍默认 manual。导入证据增加任务可写检查，终态写入返回 409 |
| [TaskManager](../pentora/tasks/manager.py) | 观察线程进入控制锁后再次检查停止是否已受理，处理本轮回归复现的重复停止问题 |

原有独立服务调用仍由各服务管理连接。传入 conn 时由最外层决定提交或回滚，内部方法不关闭借用连接。场景代码不执行 SQL。没有新增表、迁移、管理对象、事件机制或第二套时间预算。

## 三、一次业务运行如何形成数据链

1. [联调夹具](../pentora/engine/tests/test_business.py) 使用 TestClient 调用 POST /api/tasks，任务服务在一个事务内保存任务、授权范围、探索、起始事实和创建活动。测试通过 TaskService.control 进行运行控制。
2. [Server](../pentora/server/engine.py) 沿用原 runtime_factory 和四参数 agent_factory。后者收到任务号、运行号、探索服务和资产服务，测试闭包再传入同一应用的任务与发现项服务。工厂只组装组件。TaskRuntime 通过 EngineControl 启动等待放行的 EngineRuntime，启动提交并校准预算后才执行回调。
3. [EngineRuntime](../pentora/engine/runtime.py) 保留独立 Planner 和 Worker 协程，按原规则检查准入。Goals 无参数执行，先保存一个来源为 mock 的开放目标，再返回固定文本元组。目标编号保存在本次组件实例中。
4. Planner 接收事件和目标元组。等待模式先返回 None，恢复并收到 wake 后继续。规划事务创建两个 Intent 及两条从 Goal 指向 Intent 的 spawns 边。提交后把两个 Intent 主键作为工作编号返回。样本文本只存在本地夹具中。
5. Worker 仅按本次映射取文档。sample-a 的标题为“示例甲”，sample-b 的标题为空。每份文档单独提交。先将 Intent 从 open 改为 running，登记或复用 docs.example.org，建立任务关联，保存标题是否存在的事实及锚点，并添加 Intent 指向事实的 yields 边。
6. 仅空标题样本产生一条待复核候选项。发现项服务同步候选节点、资产锚点和活动。候选节点通过 derived_from 指向该事实。服务导入一份固定元数据快照，关联任务，再完成证据绑定和审计。请求、响应摘要分别来自样本名和样本文本，URL 是标签，没有网络请求。
7. Worker 把引用写回 Intent，状态变为 done。事务成功后才返回 CheckResult，包含原工作号、1 条核对记录和 mock 来源。引擎继续按已确认的工作汇总。观察线程在执行资源退出后通过任务模块结算运行、任务和生命周期活动，清理两层活动引用。应用的同一 Engine 可继续运行下一个任务。

## 四、持久记录与追溯

| 核对位置 | 正常批次的预期和实测依据 |
|---|---|
| tasks、agent_runs、任务生命周期活动 | 逻辑任务 completed，正常运行结束。业务用例读回 execution 中 completed 和 records 各为 2。运行表与结算的直接检查由原 Engine 集成测试覆盖 |
| explorations、exploration_nodes | 一个开放探索，七个节点。起始事实 1、开放目标 1、已完成 Intent 2、合成核对事实 2、候选节点 1 |
| exploration_edges、exploration_anchors | 五条边。两条事实及候选节点均可查到同一子域名资产锚点 |
| assets、task_asset_links | 每个任务可查到同一条合成子域名。全局资产可以复用，具体任务数据按任务查询 |
| findings、发现项活动 | 一条 mock 候选项，附带资产编号和合成标识。创建及绑定均有对应的探索活动 |
| traffic_evidence_snapshots、task_evidence_snapshots、finding_traffic_bindings | 任务可查到一份合成快照及其绑定。另一任务读取前一任务的快照返回 404 |

从任务节点列表按 payload.run_id 和 document 定位工作。Intent 主键等于 work_id。沿 goal_id、fact_id、asset_id 查目标、事实和资产。空标题工作另有 finding_id、snapshot_id、binding_id。finding_id 查询业务表后才能取得对应的图节点 node_id。快照的 source_traffic_id 由 mock、运行号、Intent 编号和样本名组成。由此可以独立核对一条工作，无需根据总数推断业务结果。

## 五、异常及控制边界

- **分阶段提交。** 任务创建、启动、目标、计划、每份文档和最终结算分别提交。第二份绑定后抛错，第一份已提交的结果保留，第二份工作恢复为 open，未提交的事实、候选、快照、绑定和活动一起回滚。任务失败，已确认数为 1。未完成的工作保留作历史记录，不自动领取或重试。
- **暂停和授权。** 用例让 Planner 在目标已保存后等待，暂停期间拒绝 wake，恢复沿用原运行号。场景额外要求原配置中有精确的 subdomain 规则 docs.example.org。仅授权其他子域名时，在生成业务目标前失败。此限制仅用于本地样本。
- **取消。** 同步服务调用交给 asyncio.to_thread。取消协程不强制杀死数据库线程。场景在提交前检查取消信号，运行线程退出前等待后台执行结束。提交已完成或已越过最后检查时，取消不能保证撤销该次写入。业务提交与 Engine 收到回执之间仍有窗口，不能把计数当成跨事务的完整账本。
- **并发。** 两个 Worker 可以独立接收工作。同一任务的写回事务在任务行上串行化。持锁阶段只做短业务写入，不在事务里等待人工决定。运行期间的授权复核是检查时点的判断，不提供对之后所有配置变化的全程锁定。

### 回归发现的停止竞争

首轮全量测试有 188 项通过、1 项失败。原 test_exit_after_retry_exhaustion 观察到重试次数为 [1, 1, 1, 1]。一次未修复的重跑也能通过，故增加了[确定性同步探针](../pentora/engine/tests/freeze_probes.py)。

观察线程在锁外检查后，人工停止先获得控制锁，底层已受理停止但清理仍未结束。原观察线程取得锁后直接复核，再次执行 stop，误消耗一次结算重试。修复前探针记录同一运行号两次调用。修复后在锁内复查线程存活和 stop_pending，继续等待实际退出。新探针和原用例共同通过，未更改既有断言或等待时长。

## 六、测试记录

测试使用仅监听本地 Unix 套接字的独立 PostgreSQL 集群。通过 PENTORA_TEST_PG_DSN 指向该集群，各次 pytest 会话创建随机测试库。只使用本地合成数据和 Mock Agent。专项之间存在包含关系，不能相加作为总数。

| 最终执行范围 | 结果 |
|---|---|
| pentora/engine/tests/test_business.py | 5 通过 |
| 延迟退出与控制锁竞争两个探针 | 2 通过 |
| pentora/engine/tests | 56 通过 |
| pentora/tasks/test | 38 通过 |
| pentora/graphs/asset/test | 49 通过 |
| pentora/graphs/exploration/test | 39 通过 |
| 项目全量 python -m pytest -q --tb=short | 190 通过，41.07 秒 |

[五个业务用例](../pentora/engine/tests/test_business.py) 分别验证双任务顺序运行与暂停恢复、绑定完成后异常回滚、授权范围不符、写入前停工、绑定后提交前取消。第一个用例还检查旧运行号拒绝、跨任务证据隔离、终态保护、双图引用和线程释放。回归执行期间有一次全量进程中断，表中记录的是重新完整执行并确认退出码为零的结果。

## 七、阶段结论

**通过本地单批次合成文档联调验收。** 后续 Agent 开发可以复用现有组件协议、服务接口和任务控制方式。默认应用不会自动加载测试组件。文档场景使用固定目标、内存工作映射和显式选择的测试数据，不能根据任意任务文本规划工作，也不提供进程重启后的批次重放或跨阶段原子提交。

本轮未实现四类 Agent 内部推理、真实模型、外部工具、主动测试、多轮自主规划、自动重新派发、目标达成判定或人工复核替代机制。有关基础模拟、业务场景及人工写入的区别，见[模拟执行现状与联合调用链](PENTORA模拟执行现状与联合调用链.md)。
