# PENTORA Agent 重构独立审查与验收报告

2026-12-24 · 审查对象为本地工作树 · 仅提交本报告

## 1. 判定与证据等级

**验收不通过，暂缓冻结正式 Agent 接口及其运行、回执契约。** 本地标准流程可以运行，三个正式角色只剩一套实现。但同一个双目标任务遗漏一项要求仍会完成，两个有限重试在真实调用链上均失效，独立取消能使 Engine 留在等待状态，账本能接受校验值损坏或缺少关联边的历史。现有 310 项全部通过，未覆盖上述失败条件。

建议保留现有任务、双图、Provider 与 Engine 的分工。冻结前先处理 §9 的 H1–H6，并对 M1–M8 给出兼容与验收决定。既有模块单独验收结果仍可作为各自的证据，不能替代新的组合路径验证。

|标记|含义|
|---|---|
|实测|本次在本地运行既有测试或独立诊断，后者单列且不计入 pytest|
|源码|在固定快照中直接核对的定义、调用、条件、Git 差异|
|推断|由分支或缺失检查推导的风险，未观察到对应生产事件|
|声明|来自已有报告，缺少可独立复算的原始材料|
|未验证|未接入真实模型、生产数据库或外部目标，亦未推测其测试结论|

主要参考文档为 `docs/dph/Agent架构审查与重构交付报告.md`（下称交付报告）、同目录《Agent场景解耦实现与验证报告》（下称中间报告）、`pentora/agent/docs/architecture/` 中《ARTEX_Agent协作架构总览》§一、《PENTORA Agent 详细架构设计》对象作用域表、《PENTORA Agent 通用业务契约与架构重构设计》v0.2 §§3–5、7 和上轮溯源验收报告。ARTEX 分析中的任务级角色集合、按工作隔离、循环负责并发可作对照。ARTEX 的多任务、租约、长会话和工具机制未视作 PENTORA 已实现或本次验收前提。未重新运行 ARTEX。

## 2. Git 基线与完整变更范围

基线为 `9232f78644c479c596ed4aaa250d4c5773383bc7`，提交说明“发现agent高度绑定固定业务逻辑，问题发现”。首次 `git status --short -uall` 有 19 删、5 改、17 个未跟踪文件。当时仅对已跟踪文件执行 diff 得到 24 文件、+50/−3829。审查过程中这些变更被暂存，HEAD 未移动，审查者没有执行 add、commit 或还原。固定索引树 **`21ee25c9f3db5ae11cb2a88334e9652118cef268`**，与审查结束写报告前工作树核对无差异。未保存首次未跟踪文件逐字节快照，以下结论对应固定树。无法由未提交的 Git 变更独立证明作者身份。

完整比较 `git diff -M 9232f78 21ee25c9` 为 **41 文件，新增 17、修改 5、删除 19，+3249/−3829，Git 识别重命名 0**。用 `git ls-files --others --exclude-standard` 再查，写报告前无剩余未跟踪文件。以下清单中 A 表示起初未跟踪后纳入快照。报告本身不计入。旧版文件消失与新文件出现不自动视为等价迁移。

|范围|文件（同目录合列）|归类及行为|
|---|---|---|
|A 4|docs/dph 两份上述报告，agent/docs/architecture 下通用业务契约设计和上轮实现与验收报告|历史、设计、交付声明|
|A 4|pentora/agent/agents/{__init__,goals,planner,worker}.py|正式角色入口，执行语义变化|
|A 5|pentora/agent/materials/{__init__,contracts,ledger,rules,tools}.py|共享材料、规则、持久化及模拟读取，仍有场景限制|
|A 1|pentora/agent/core/io.py|数据库线程取消逻辑集中|
|A 3|pentora/agent/tests/test_{agent_lifecycle,agent_workflow,material_contracts}.py|11 个收集项|
|D 11|pentora/agent/goals/{__init__,agent,models,prompt}.py，planner/{__init__,agent,models,prompt}.py，worker/{__init__,agent,documents}.py|旧角色删除，旧目录、模型、API 导入失效，未保留兼容包|
|D 1|pentora/agent/core/document_views.py|旧视图、故障分类和容量模型不再走原路径|
|D 7|pentora/agent/tests/scenarios/ledger_probe.py 及 §7 的六个旧测试文件|离线探针删除，六份测试删除 181 项|
|M 2|pentora/engine/models.py、runtime.py|检查点字段更名，新增异常映射，取消行为退化|
|M 2|pentora/graphs/exploration/service.py、store.py|删旧批量、进度、回执方法，切换受管标记，历史语义改变|
|M 1|pentora/server/engine.py|工厂、来源及结算摘要改变|

交付报告 §§2–4 与 §§9–10 描述了不同工作树。中间的 materials 三角色、materials/io.py、agent/contracts.py、document_records.py、test_record_contracts.py 和 test_material_workflow.py 在 HEAD 中原本就不存在，不能列作 HEAD 的删除或重命名。当前图服务还删去 goal_batch_in、initialize_goals_in、planning_snapshot_in、commit_plan_in、record_document_result_in、document_receipt_in、document_marker_in 及 Store 的 document_receipt、planning_rows、save_progress 等。未发现 DDL、迁移文件、数据库版本或配置变更。完整差异的 `git diff --check 9232f78 21ee25c9` 报交付报告第 200 行、materials/tools.py 第 87 行文件尾空行。仅检查未暂存区不能复核“通过”的声明。

## 3. 最终目录、依赖与契约

以下为 agent 包运行源码和默认收集测试，省略文档及缓存。后文 A 指 pentora/agent/agents，M 指 pentora/agent/materials，C 指 pentora/agent/core，其他路径以 pentora 为根。

```text
pentora/agent/
  agents/      __init__.py  goals.py  planner.py  worker.py
  materials/   __init__.py  contracts.py  rules.py  ledger.py  tools.py
  core/        __init__.py  context.py  io.py  memory.py  mock_tool.py
               models.py  prompt.py  session.py  transcript.py
  tests/       test_components.py  test_session.py  test_agent_lifecycle.py
               test_agent_workflow.py  test_material_contracts.py
  docs/
```

**源码结论**　A/__init__.py 只导出三个正式类。检索 Python 源文件未发现旧角色包导入、Document/Material 三角色兼容别名、document_goals_factory、document_planner_factory、material_workflow_factory 或 document_checkpoints 的运行引用。Engine 同名 Protocol、engine/tests/mocks 的替身及 GoalRef 不构成第二套正式实现。server/app.py:37–53、server/engine.py:87–115,130–148 保留显式 goals_factory 和通用 agent_factory 注入，两者互斥。默认不装配正式角色，Engine 无组件分支等待关闭。单批次和多轮控制协议仍共存。新入口只在显式构建时启用。现有全量导入、应用启动及角色调用中未观察到循环导入，未做所有第三方调用者兼容认证。

```text
应用生命周期 → assemble_engine → Engine + TaskManager(runtime_factory)
运行创建 → agent_workflow_factory 返回的 build → Components
  GoalsAgent ← _VerifiedPlanner 包装的 PlannerAgent、WorkerAgent 共享引用
  各角色 → C/AgentSession → Provider
  各角色 → C/io.database_call → TaskService.run_transaction → M/ledger
  Worker → M/tools.MockTool → MockData
  Planner、Worker、ledger → M/rules
  ledger → ExplorationService.create_node + ExplorationStore + 直接 SQL
```

|逻辑契约|实际定义和流向|边界判断|
|---|---|---|
|Goal|M/contracts.py:151–169,259 起，MaterialGoalDraft → MaterialGoal → goal 节点及 material_goal、material_goals_initialized|保留目的、交付清单、字段、区间、引文和版本。任务级 scope 参与校验及摘要，旧逐目标 scope_refs、constraint_refs 未等价保留|
|Intent|M/contracts.py:170–193,202–221，MaterialWorkDraft → WorkSpec → intent、material_published 和 material_plan.items|goal_id 表示序号，真实目标节点由 ledger:319 查找。work_id 是节点 ID，result_ids 是前置结果 Fact ID。工作指纹包含问题文本，文字改写可改变指纹|
|Observation|M/contracts.py:223–257，MaterialObservation 在调用内生成，public 投影给模型，record 进入成功回执|工作内 O 序号、调用 ID、工作 ID 语义不同。公开投影不含调用 ID、工作号，持久化投影包含原始行|
|WorkResult|M/ledger.py:398–423 的 result_payload、receipt 字典及 engine/models.py:30 起的 CheckResult|没有同名统一强类型 WorkResult。Fact、审计回执、调度计数各有职责，多个字典间靠手工对照|
|业务规则与模拟环境|M/rules.py:86–165,171–243、M/contracts.py:46–149、M/tools.py:18–86|MockTable、MockData、MaterialCase、MockTool 是运行路径强依赖。具体馆藏和台账数据及剧本在 tests/test_agent_workflow.py:31–149,178–250|

角色层已摆脱 A1/B1/S1 固定工单。材料表、左右表键、字段、页和五种操作仍是协议的一部分。C/mock_tool.py:15–27 和 C/models.py:52–72 还保留独立 document_lookup 契约。两个 MockTool 不走同一个审计接口。没有第二套正式 Agent，但“公共契约全部统一”和“核心不依赖测试替身”均未成立。

## 4. 实际执行链与对象作用域

|对象|创建、持有和退出|
|---|---|
|Engine、TaskManager|每次应用装配各一份，不是跨进程单例。tasks/manager.py:43–51 和 engine/engine.py:34–43 各自拒绝第二个活动运行|
|TaskRuntime、EngineControl|server/engine.py:90–115 每个 run 创建。Manager 持有任务控制对象，Control 持有 Engine、组件和授权回调，结算摘要随任务审计提交|
|EngineRuntime|Engine.start 每 run 一份，后台线程运行 asyncio 循环，贯穿所有批次。engine/runtime.py:96–125 创建 1 个 Planner 循环和配置数量的 Worker 循环，退出时取消、gather、观察异常。engine/engine.py:133–172 停止和释放|
|三类 Agent|server/engine.py:139–148 每次 build 各创建一个。Planner 经包装器调用，Worker 实例由 1–8 个协程共享。不是按 Worker 数量复制对象|
|WorkExecution、WorkContext|engine/runtime.py:30–46,321–358 每项工作登记执行句柄、暂停时间及预算，finally 移除。A/worker.py:36–47,88–107 每个未交付工作独立保存规格、输入摘要、前置结果、会话 ID。观察数组、工具、局部计数属于单次调用|
|Session、Provider|Goals 每次实际推理一次会话，Planner 每轮的每次尝试独立会话，Worker 每个需要推理的工作共用一份多回合会话。工厂被请求的次数不能证明底层客户端数量。角色通过异步上下文退出，Provider 由外层上下文关闭，Session 不负责关闭借入的客户端|

1. **开始。** 应用启动时已装配 Engine。tasks/service.py:165–237 启动任务时才创建运行，控制层使用 deferred 和 gate。server/engine.py:101–111 检查当前 run、状态、探索、原审批集合和约束。EngineRuntime._admit 在有需要的准入点复核，拒绝或不可用时停止或失败。
2. **Goals。** engine/runtime.py:245–262 接收开始事件。A/goals.py:42–67,89–153,155–250 从运行事务取任务与 profile，核对 MaterialCase、读取已提交目标和材料摘要。在事务外通过模板、Session 和 Provider 获取结构化候选。检查复核标记、数量、空白、重复及引文位置。提交前核对输入摘要，在同一事务写节点、根边和活动。正常及提交结果未知时均另开事务回读。返回文本元组，保留引用、阶段、错误和用量。已有有效目标直接复用。_VerifiedPlanner 在每轮交接时调用 goals() 再核对。
3. **Planner。** A/planner.py:38–64,68–122,124–238 串行检查 loop、phase、run 及目标文本。读取目标、历史结果、已发布指纹、材料结构和可选资产计数。模型提出 dispatch、review 或 finish，程序核对操作、字段、前置结果和引用，分派一至四项。提交时检查快照，写工作、边和活动，正常返回事务结果，异常分支按 decision_id 查找。输出 PlanDecision。Engine 核对轮次、回执和工作编号，队列 join 后发 batch_finished。Engine 的 wait/retry 分支没有对应正式规划草案。
4. **Worker。** A/worker.py:88–230 先在运行事务读取工作，已有回执可直接返回计数。其余工作在独立 Session 内执行。模型请求先接收问题、操作、可读表及前置结果，再选择 read、answer 或 review。read 只读获准表页，下一轮用户消息包含观察。最多 6 轮，最多 6 次读取，连续 2 次无进展失败。若第 6 轮仍读取，就没有剩余回答轮。answer 解析 JSON 并拒绝重复键，检查覆盖及规则。**模型提供候选，程序用完整材料独立计算 expected，比较一致后 Fact 和回执均写 expected。** 没有模型响应时不会自动替模型完成工作。脚本响应也能走完这条路径，不能证明真实模型分析过观察。
5. **结果与结算。** M/ledger.py:365–437 写 confirmed Fact、yields 边、Intent done 和 material_result。Goal 保持 open，Intent 主路径由 open 直接到 done，执行中和停靠状态属内存。单项工作事务独立，另一项失败不撤销已提交结果。Engine 只统计合法 CheckResult，最终检查活动工作和队列。tasks/service.py:136–155,267–358、tasks/repository.py:192–201 处理终态、重试、execution 审计及释放。completed、图中目标达成、人工确认是不同结论。

## 5. Agent Core、会话、授权与事务

**上下文与审计。** C/session.py:21–25,49–80,171–277 将来源与具体 Provider 类型绑定，渲染 PromptTemplate 后调用 build_context，再交给 Provider.complete，校验来源、请求标识、档案及结束原因。C/context.py:43–55,79–135 默认按字节裁剪，保留不可裁掉的当前输入。A/worker.py:49–64,141–197 把累计观察重投影成下一轮用户消息。故成功读取的行能被后续模型看到，但在 read 结束与下一轮受理之间取消时，这一观察尚未进入历史。历史中也没有独立的工具返回消息或 Core ToolAudit。当前输入本身过大时裁旧回合不能解决容量问题。

三类 Agent 均未传 TranscriptStore。Session 内存历史、模型可见窗口与数据库活动是三份不同信息，不具备本次正式路径的 Transcript 恢复证据。C/session.py:241–277 记录成功或失败回合，C/memory.py:usage_tracker 将已尝试请求的已知值和未知次数分开。Goals 成功用量入初始化活动，Planner 的成功用量只在 self.usage 中，Worker 取成功交付前的会话快照入回执。无法据此重建所有失败尝试的账单。外层异步上下文负责归还资源，C/io.py:7–23 屏蔽数据库线程取消，设置取消标记并等待线程结束。线程阻塞没有硬中断保证。Planner 资产计数使用普通 to_thread，关闭与阻塞场景未独立压测。

**授权与图。** tasks/service.py:52–74 的 run_transaction 锁任务、核对 run_id、运行状态、原批准范围和约束。A/goals.py:89–116 再核对原文、探索归属、配置和来源。M/contracts.py:142–149 检查已审核范围为运行范围子集。材料标识与真实资产权限没有自动映射，MockTool 表权限由工作内计算，不新增审批。正式角色使用资产计数，未发现对应资产登记、锚点、Finding 候选或证据写入调用。与旧 Worker 的合成资产及候选能力相比范围收窄，不能声称已完成双图写入联调。

M/ledger.py:40–66,90–104,162–195,210–295,298–343,365–437 使用事务传入的同一连接，包含手写 SQL、graph.create_node 和 graph.store 直调。原子提交与是否经过业务服务是两项不同检查。目标批、一次规划、单项工作分别提交。中间出错可留下合法的部分记录，不能解释为整次任务都回滚。快照按探索查询并核对任务、运行、输入、来源及载荷。计划、工作和结果分别以 101/201/201 条探测溢出，超过 100/200/200 拒绝。对重复结果、边和回执未做同强度核验。未观察到跨任务数据泄漏，正式路径的跨任务异常回归不足。

**暂停、取消和结算。** engine/runtime.py:30–46,145–239,321–358 将单工作预算与任务截止取较早值，已确认停靠时间可排除。暂停关闭 gate，工作到检查点后停靠，保留槽位及 Session。恢复重新准入，过期和撤销不应放行。成功后才 task_done，失败不制造空批次完成。任务主动停止时先设置 ending 再取消后台协程，与 §8 中独立取消不同。现有 Engine 回归覆盖控制和迟到结果的通用分支，不能证明新 Worker 在重试、工具返回、提交与确认之间的每个竞争窗口都安全。

## 6. 独立测试方法与结果

使用仓库 `.venv` 和随环境安装的 pgserver PostgreSQL，在独立临时目录初始化仅 Unix socket 的集群。conftest.py 的 database_dsn 按调用创建随机库并销毁。显式指定测试 DSN，未走 Settings.load 的数据库回落。集群已停止并清理。不读取真实模型凭据，不修改运行配置，不使用工作库。未修改测试断言、业务文件或交付报告。

实际命令按路径变量归一，T 为本轮临时目录，P 为仓库虚拟环境的 Python 绝对路径，B 为该环境 pgserver/pginstall/bin。代码基线仅在临时副本收集。

```bash
export PENTORA_TEST_PG_DSN="host=$T port=55439 dbname=postgres" PYTHONDONTWRITEBYTECODE=1
git archive 9232f78 pentora tests conftest.py pytest.ini | (mkdir "$T/base"; cd "$T/base"; tar xf -)
"$B/initdb" -D "$T/db" -A trust --locale=C -E UTF8
"$B/pg_ctl" -D "$T/db" -l "$T/pg.log" -o "-k $T -p 55439 -c listen_addresses=''" start
(cd "$T/base"; "$P" -m pytest --collect-only -q)
"$P" -m pytest --collect-only -q
"$P" -m pytest -q --junitxml="$T/full.xml"
"$P" -m pytest -q pentora/agent/tests --junitxml="$T/agent.xml"
"$P" -m pytest -q pentora/agent/tests/test_agent_lifecycle.py
"$B/pg_ctl" -D "$T/db" -m fast stop
```

|本次独立执行|收集或通过|失败 / 错误 / 跳过|耗时|
|---|---:|---|---:|
|9232f78 收集|480|仅收集|1.18 秒|
|当前收集|310|仅收集|0.19 秒|
|当前全量|310 通过|0 / 0 / 0|63.62 秒|
|Agent 专项|54 通过|0 / 0 / 0|14.74 秒|
|生命周期与异常专项|5 通过|0 / 0 / 0|12.05 秒|

专项互相包含，不累加。pytest.ini 还收集 audit_probes.py 和 freeze_probes.py。没有把旧版 480 项记作本次通过。独立诊断在 §8 单列。

## 7. 删除与迁移专项核账

### 7.1 数字来源

- **实测**　按相对路径和完整参数化 node ID 求集合，旧 480，现 310，交集 299，旧独有 181，新独有 11。即 480 − 181 + 11 = 310。
- **历史工件**　找到上轮临时目录 `pentora-contracts.QJlaLsAc/run.xml`，JUnit 为 487/0 失败/0 错误/0 跳过。原 Agent 测试文件数目与基线收集项一致，额外 test_record_contracts.py 七项有函数名。该 XML 未包含本次工作树的 Git 身份。
- **声明与推算**　中间报告 §5.1 称 487 全保留，另加工作流 2 和契约 3，合计 492。未取得 492 时点完整源码及 node ID 列表。以报告为条件，当前 11 项中 5 项可按场景和职责对应此前新增项，净新增生命周期 5 及指纹 1。故 492 − 181 − 7 + 6 = 310，净减 182。此式解释数量，不能证明五项逐断言相等。

|模块|基线 → 当前|覆盖结论|
|---|---:|---|
|任务、Engine、双图、LLM、顶层 tests|38→38、72→72、88→88、50→50、8→8|256 个 node ID 均保留，测试文件无差异|
|Agent Core|test_components 15→15，test_session 28→28|43 个 node ID 均保留|
|旧正式 Agent 及文档工具|181→0|六个文件删除|
|新 Agent、材料|0→11|工作流 2、生命周期 5、材料契约 4|
|Agent 合计|224→54|正式路径明显缩减|

Engine 仍有 test_pause_drain_and_old_notifications、test_stop_between_commit_and_receipt、test_final_commit_lost_ack、test_pause_resume_rollback_keeps_work_gated、test_revocation_before_commit、test_delayed_outer_pause_reconciles 等。底层 Session、Provider、任务授权与图事务测试仍执行。旧角色与这些模块组合时的保护不由底层测试自动继承。

### 7.2 六个删除文件逐组核查

表内函数均省略 test_ 前缀，括号为基线实收数量。按组的主要性质归类，部分迁移同时写明缺口。合理删除只指旧业务特有断言。未找到能证明整组仅因重复而删除的证据，“重复测试删除”可确认数为 0。无法确认的中间版本单列。

|基线文件|函数及收集数|归类及现有对应|
|---|---|---|
|test_goals.py 31|semantic_vectors(4)、reject_partial_or_misclassified(4)、explicit_rule_in_goal(1)|固定文档动词、类别与内嵌规则样本可合理删除。防漏目标与约束仍有效，H1 已复现缺口|
|同上|invalid_batch(14)、core_transport(8)|仍有效但删除。空批、重复、越界、伪造范围及两个端点模拟传输错误无新正式角色等价组|
|test_goals_integration.py 39|roundtrip(2)、batch_rollback(3)|部分迁移到 test_material_workflow 和 test_goal_batch_rolls_back_atomically。后者仅第二次 create_node 失败，缺加边、活动故障和连续运行|
|同上|asset_context_and_local_projection(1)、cancel_before_commit(1)、gate_and_first_authorization(1)、inflight(6)、mixed_audit(1)、operator_config_is_pinned(1)、origin_integrity(3)、parallel_initialization(1)、previous_and_changed_goals(6)、receipt_race(3)、rejected(9)、uncommitted_start_has_no_model_call(1)|仍有效但删除。缺首次放行、暂停/撤销/关闭、配置锁定、重复初始化、提交未知、来源完整性及拒绝输入|
|test_planner_contract.py 9|decision_shape(1)、p04_contract(7)、p05_projection(1)|固定 key、wait 形状可合理删除。伪造决定、布尔编号、重复和投影裁剪仍有效但删除。test_unknown_column_is_rejected_before_execution 只覆盖列名|
|test_planner.py 37|p03_p12_p18_protected(1)、p06_p07_rounds(4)、p08_p19_barrier(3)|部分迁移。新工作流检查两种数据、并发阈值和三个计划活动，test_managed_material_nodes_are_protected 检查一个节点。未覆盖旧边保护、乱序和 1/2/8 工人矩阵|
|同上|p01_control_rollback(1)、p02_p11_p13_p14(6)、p05_p14_cancel_provider(1)、p05_p16_bounds(5)、p07_reordered_feedback(1)、p09_atomic(4)、p10_confirmation(3)、p10_duplicate_batch(1)、p15_worker_failure(2)、p16_stall(1)、p17_final_race(3)、p19_reuse(1)|仍有效但删除。旧持久化 wait 和进度表特有断言可退役。缺提交前后取消、原子写、回执冲突、重复批次、停滞和终态争用。新重试测试只测方法壳|
|test_document_tools.py 34|registry(1)、strict_arguments(5)、foreign_declaration(1)|旧视图目录特有声明可合理删除。参数类型和跨工作授权部分迁移到 test_read_only_tool_scopes_pages_and_denies，缺完整负例|
|同上|binding_and_isolation(1)、feedback(5)、ordered_delivery(2)|部分迁移到两个工作流。缺交换完成顺序、空集、无进展和轮数边界|
|同上|checkpoint_failure(4)、confirmed_pause_only(1)、deadlines(1)、expiry_rolls_back(1)、graph_rollback(4)、ineligible_work(3)、typed_failure(5)|仍有效但删除。锚点特定业务已退出，仍缺图写后失败、超时、取消、过量返回和工作准入|
|test_worker.py 31|bounded_views(1)、candidate_rollback(1)、document_delivery(3)|固定视图和文档候选可合理删除，但原有候选链退出属于功能变化。普通交付部分迁移到新工作流，缺模拟传输、资产与候选事务|
|同上|cancel_write(2)、competing_delivery(1)、context_trim(1)、inflight(5)、invalid_id(5)、observation_integrity(1)、park(4)、reuse(1)、transaction(6)|仍有效但删除。缺重复会话、非法工作号、上下文裁剪、停靠恢复失败、迟到写、回执丢失和篡改。错误答案测试仅覆盖其中一条拒绝路径|

scenarios/ledger_probe.py 是手工离线探针，不计入 pytest 的 181。删除降低旧轨迹复查便利性。旧版本可由 Git 基线追溯。

### 7.3 中间版本及新增项

1. 历史 JUnit 七项为 test_goal_provenance 两组、test_offset_after_inline_rule、test_missing_source_rolls_back、test_result_ownership、test_verified_delivery、test_duplicate_call_across_batches。旧类特有构造可退役。来源回读、跨工作调用编号、结果归属及丢失字段回滚仍有效，现有工作流只检查非汇总 Fact 引用非空。缺少等价故障注入。
2. 中间 test_material_workflow 两场景与当前 test_agent_workflow.py:253–282 的 test_material_workflow[scenario0]、[scenario1] 可对应。中间工具、复算、错误拒绝三项与 test_material_contracts.py:18–52 三函数可对应。归为已迁移覆盖业务主题，旧版具体断言归为无法确认。
3. 新增 test_work_fingerprint_distinguishes_question、test_goal_batch_rolls_back_atomically、test_wrong_worker_answer_is_rejected、test_managed_material_nodes_are_protected、test_planner_retries_transient_llm_errors、test_worker_retries_transient_llm_errors。最后两项通过不证明真实 Session 重试有效。

## 8. 独立诊断记录

通过同一临时集群的 conftest 随机库、已有 test_agent_workflow.application 与馆藏夹具，在独立 Python 进程中运行离线诊断。保留真实 Engine、三个正式角色、AgentSession、任务和图服务。只变更内存输入或 MockLLMProvider 发送端的首次返回，不改测试文件、断言或业务代码。通过 observer 退出、任务详情和 task_lifecycle.metadata.execution 交叉读取。本表为第二组诊断，关闭测试夹具的人为等待，两个 Worker 仍由 Engine 配置。G/P/W 是模拟发送端的实际调用次数，含抛错的调用。所有表内任务退出后 Engine.active_runtime 为空。

|场景与触发条件|G/P/W|已存目标 / 规划活动 / 结果活动|实际状态与错误|
|---|---|---|---|
|双目标原始脚本对照|1/3/7|2 / 3 / 3|completed，completed=3，records=3|
|保留双要求原文，脚本只提出计数目标及工作，后续汇总|1/3/4|1 / 3 / 2|completed，漏掉缺失来源清单|
|保留两个目标，把第二项工作也改为不同问法的总数统计，正确返回 3|1/3/7|2 / 3 / 3|completed，缺失来源目标无对应交付|
|首个 Planner 模拟发送抛 transport，其余正常|1/2/6|2 / 1 / 2|failed / conflict，第一批完成后无法继续|
|首个 Worker 模拟发送抛 transport，其余正常|1/1/4|2 / 1 / 1|failed / loop_failed，本次另一工作已提交|
|Goals 提出复核|1/0/0|0 / 0 / 0|failed / material_review_required|
|Planner 提出复核|1/1/0|1 / 1 / 0|failed / planning_review|
|Worker 提出复核|1/1/1|1 / 1 / 0|failed / conflict|

另以单工作复核 Worker 传输错误，发送端只调用一次，结果为零，任务失败。并发失败时保留多少已提交工作受提交时序影响，不能把上表一项已提交当成稳定保证。复核样本只要求审核不触发真实模型。

**取消独立诊断。** 使用 engine/tests/mocks.scenario 与真实 Engine，Planner 在未收到停止请求时单独抛 asyncio.CancelledError。等待事件循环异常处理器发信号后取样，得到 CancelledError、ending=False、线程存活。随后显式 stop 和 release，线程退出。此项验证了未触发自动收尾，不声称配置了外层超时的所有任务都会永久挂起。

**回读故障诊断。** 正常馆藏任务落库后，以临时库中的独立回滚事务调用历史读取方法，不经正式写 API 造假，也不更改实际工作库。仅用于检验数据损坏时的检测能力。

|操作|实际结果|证据边界|
|---|---|---|
|正常 read_plan_state|3 个结果|对照|
|将 3 个 material_result 的 receipt.checksum 改为无效值|仍读出 3 个结果|回执校验值没有参与读取验证|
|独立事务移除 3 条 yields 关系|仍读出 3 个结果|结果读取没有核实边。没有证明普通接口能删除受管边|
|仅将一条 Intent 活动从 material_published 改标 document_published|managed_document 由真变假，referenced 仍为真|证明旧标记保护退化，不代表能够改写终态任务|
|保持 mock 目标记录，历史读取时改用 openai 来源参数|existing_goals_review|来源不能任意混用，未发出模型调用|
|对冻结 WorkSpec 的 fields 列表追加一项|同一实例 fingerprint 变化|浅冻结可复现，未观察到并发串写|

## 9. 问题分级与最小处置建议

### 高优先级，阻止冻结

#### **H1　目标遗漏及错误交付可被结算为成功〔实测，业务完整性〕**
A/goals.py:146–179 检查候选非空、来源片段及去重，未证明任务要求均被承接。M/rules.py:128–162 检查目标序号、字段与已知结果。A/planner.py:149–163 的 finish 只验证引用存在、无未结束工作及目标序号集合相等。engine/runtime.py:290–299 随即允许 completed。§8 两个负例均通过，第二个甚至有与成功对照相同的计数。建议把“运行已结束”与“交付已验收”分开记录，无法证明要求与结果对应时保留未决并交人工核对。冻结复验须同时拒绝漏目标和错配结果，不能仅增加数量断言。

#### **H2　Planner 瞬时错误恢复后自锁〔实测，实现〕**
A/planner.py:189–197 捕获错误后写 self.error，随后成功没有清除。199–204 要求 idle，237–238 依据旧错误将阶段设为 closed。第一轮确实可发布，第二轮调用被拒绝，导致已持久化批次对应失败任务。tests/test_agent_lifecycle.py:61–75 只调用重试函数。建议区分历史尝试错误与本轮最终状态，验收应覆盖恢复后跨批次调用、同一决定只提交一次及用量归属。

#### **H3　Worker 重试与 Session 去重冲突〔实测及源码，异常处理〕**
A/worker.py:127–134,160–165 在同一 Session 重传同一个 TurnInput。C/session.py:179–183,229–230,253–276 已将失败回合登记，再用同一 request_id 得到仅含已有结局的 TurnResult，不含可解析响应。Worker 仍取 response.parsed。实测单工作仅一次发送，双工作最终 loop_failed。tests/test_agent_lifecycle.py:78–91 的自定义 Session 没有请求去重，掩盖了该问题。建议先定义失败回放语义，无响应时保留原失败并停止解析。用真实 Session 验证瞬时错误、超时、取消、重复请求、预算和单次业务提交，不允许重复写回。

#### **H4　独立取消导致退出回调自身失败〔实测，运行资源〕**
engine/runtime.py:96–130 在 ending 未置位时直接访问 handle.exception()。对已取消的 Task 会再次抛 CancelledError，finish 未执行，_serve 继续等待。相较基线的无条件失败收尾，这是新回归。影响活动名额和等待线程。建议先识别 cancelled，区分有意停机与异常退出，保证所有意外退出都能进入统一收尾。保留实际退出后才释放运行的要求。需复验独立取消、同时停止、超时、后续任务启动。

#### **H5　回执及关联完整性不足〔实测、源码，事务与审计〕**
M/ledger.py:210–295 校验元数据、节点摘要和复算值，却直接采信 metadata.receipt，不检查其 checksum、观察与 Fact 引用的一致性及真实边。A/worker.py:99–100,206–228 正常提交返回后只比答案和 conversation，只有异常路径另开事务。Planner 同样仅在异常时调用 _confirm，M/ledger.py:338–343 只按探索与决定号取记录。server/engine.py:118–127 的“核实边”注释不能由 Goals 回读实现证明。§8 数据损坏仍被接受。建议明确事务返回与独立确认两种证据，复核归属、工作、唯一关联、版本、摘要、回执和边，任何矛盾进入未确认状态。摘要仅检错，不证明来源真实性。

#### **H6　历史受管标记退化〔实测仓储、静态影响，向后兼容〕**
graphs/exploration/store.py:500–504 只接受 material_goal、material_published、material_result，基线原有 document_published、document_result 被移除。service.py:126–131,310–322 的节点和边保护依赖该谓词。未提供迁移。旧标记不能再触发专用编辑与边保护。终态可写性限制和 store.py:121–128 的活动引用删除检查仍在，历史活动普通分页也未删除。建议保留历史标记的只读识别并独立测试可写、终态、软删除三种任务。该要求不需要恢复旧 Agent。

### 中优先级，影响接口和验收范围

|编号及证据|位置、问题与影响|建议及复验|
|---|---|---|
|M1 来源与配置〔实测读取、源码〕|server/engine.py:130–147 可分别声明三角色来源。A/goals.py:102–113 只按 Goals 来源读档案，A/planner.py:88–99、A/worker.py:88–95 各用本角色来源回读同一套记录。M/ledger.py:124–139,198–211 要求来源相同。异源组合可能被拒。server/engine.py:64–77 任一配置为 openai 就标 mixed，不能证明角色实际发起过调用|明确支持的组合，不支持时在启动前拒绝。结算区分配置、实际请求、工具数据来源和未进入的角色|
|M2 授权复核及服务边界〔源码、推断〕|A/goals.py:89–113 手写 SQL 未使用 tasks/service.py:64–74 的 goal_inputs_in，缺少 tasks/repository.py:56–73 原范围、公司、约束、档案共享锁及版本读取。任务锁和准入复核仍生效，但相关行并发变化的等价性未获证明。M/ledger.py:60–66,184,320–322,414–416 直写活动及 Store，跳过公开边保护和状态迁移入口|由业务服务明确内部受管写入与授权锁的责任。用撤销与写入竞争、错误探索、状态迁移和写后失败回滚验证。未证明实际越权|
|M3 浅冻结与输入边界〔实测、源码〕|M/contracts.py:33–40,202–220 的 frozen 模型含可变列表。指纹跟随原地修改。M/ledger.py:300–309 在重放匹配前检查已变化的快照，即使命中决定号也只比操作名等局部信息。371–374 同会话已有结果未完整比较提交内容|按不可变快照核对回放，拒绝同号异内容。分别验证提交后失联、同会话不同值和竞争提交|
|M4 复核、重试和错误分类〔实测、源码〕|A/goals.py:155–159,235–250 的 review_required 不满足 endswith("review")，内部阶段可为 failed。A/worker.py:198–200 将复核归为 Conflict。engine/runtime.py:11–28,290–293 对 Planner 复核也结算 failed，分类依赖精确类名，意外错误仍落 loop_failed。A/planner.py:189–197、A/worker.py:127–134 只对 transport、rate_limited、timeout 名义最多三次，等待 1、4 秒。等待可取消，但没有在每次重试前重新停靠或核对剩余预算，Planner 请求无显式工作截止，Worker 复用旧截止|保留人工复核、格式失败、技术失败、取消的独立原因和首个故障。预算不足应停止重试。只在确定授权与剩余预算时受理。未实测超期执行|
|M5 观察、审计与隐私〔源码〕|A/worker.py:141–197 在 Session 外直接使用工具。M/contracts.py:242–257、M/ledger.py:390–420 在成功活动保存整行，失败或中途取消无等价逐调用持久审计。graphs/exploration/service.py:358–361、store.py:68–74 通用活动查询取整行。去重集合局限单次提交。M/tools.py:32–65 返回表全部列|当前仅合成数据，未发现真实信息泄漏。明确字段可见性、最小保留、跨工作标识归属及失败审计要求。不要把缺失审计当作未调用|
|M6 会话容量、用量与脚本偏置〔源码〕|A/planner.py:48–56、A/worker.py:49–62 仍有 books、101、count=3 样例，最后一个恰好等于馆藏答案。M/contracts.py:107–111 的 overview 含行数。A/planner.py:118–122 仅记录成功用量。C/context.py:102 起裁剪旧消息，当前累积观察无法靠裁旧轮缩小。6 轮与单页 2 行可能使合法材料无法完整交付|从验收输入移除与期望答案相同的例值，独立检查容量、Token 未知值与失败尝试。无法处理的输入需有明确未决原因|
|M7 测试代表性〔实测、源码〕|tests/test_agent_workflow.py:60–149,253–282 由脚本预设目标、首批、下一轮汇总与答案。active 只增不减，场景是模块级可变实例。首次在未同步时设置了双进入屏障，不能据此测得整段峰值或可重复使用的上限。test_agent_lifecycle.py:20–91 未覆盖真实重试链及校验后的取消|恢复 §7 的高风险性质。保留脚本回归，同时独立验证各错误、完成条件及隔离。不可用脚本成功作真实推理验收|
|M8 业务契约与数据路径收窄〔源码〕|A/goals.py:42–45、A/planner.py:68–71、A/worker.py:70–73,141，M/contracts.py:115–149,170–221 强依赖 MaterialCase/MockData、五类表操作及本地 MockTool。旧 document_receipt、save_progress 与资产、Finding 候选联调退出。当前 activity 为账本，未显示等价历史读取和恢复|将适用范围限定为本地材料流程，人工确认退役的业务能力和历史保留要求。不得按 v0.2 全部交付或自动恢复验收|

### 低优先级，技术债务与文档

- **L1〔源码〕** engine/models.py:75–85 的 Worker Protocol 只声明 check，正式 Worker 只有 check_with_control，运行依赖 checkpointed_worker 分支。A/goals.py:72–87 仍有未使用的 _thread，M/ledger.py:40–47 的 _task 和 exploration/store.py:133–154 的 goal_batch、spawned_goals 未查到正式调用。建议校对类型、注释和内部死代码，保留必要历史读取职责。
- **L2〔源码〕** 交付报告 §§3、4 仍列已删包、materials/io、按批次 EngineRuntime 和多个 Worker 实例，后文又称每运行一份。实际关系见 §§3–4。另见 §2 空行检查。建议将报告固定到可重现代码树，保留不同时间点的记录，修订最终状态表。

## 10. 真实模型证据核查

|来源|能够确认|不能确认|
|---|---|---|
|中间报告 §5.2 之后的 DeepSeek 说明，约 239–247 行|声明单独 Goals 返回两个候选且请求人工复核，明确未跑真实 Planner/Worker|不能算一次成功初始化或三角色完整执行|
|交付报告 §§8–10|声明单目标计数成功、另次 loop_failed、至少两次馆藏成功、一次台账 material_review_required、一次 mixed 和两轮规划|没有可联结同一 run 的三方请求、阶段活动、结果、模型回执和终态原始工件。不同成功数字可能是累积记录，无法确认次数、版本或根因|
|agent/docs/worker/ledger/trace.json|mode 为 offline_contract_and_negative_control，model_trace 为空且 model_usage 为 null。属于旧预检|未证明本次 DeepSeek 有调用、成功或失败|
|本轮现有测试、独立诊断|正式角色、真实 Session、Engine、图服务与临时 PostgreSQL 实际工作。MockLLMProvider._send 由脚本替换，材料工具本地只读|不是 SDK 模拟传输或真实模型证据。LLM 目录 50 项只按模块回归计数，不能外推为三角色 SDK 联调|

核查范围为工作区报告、可定位的轨迹、已有测试输出及本轮临时库。未取得与本次真实运行可对应的脱敏原始日志、运行快照或数据库导出，未访问正式数据库、凭据、外部目标或模型 API。**本轮新增真实调用 0，独立确认历史三角色真实联调次数未知。** 源码具备 Provider 入口只证明可能调用。传输层 validation/invalid_output 属输出校验失败，复核是业务未决，loop_failed 是技术分类兜底。§8 已在纯模拟环境复现后者，因此无法把交付报告中的失败归因于模型不稳定。

人工复验材料至少应能按代码树、任务、运行、角色、会话与请求标识对应实际 Provider 类型、脱敏的结束原因和用量、模拟数据来源、业务回执及最终审计。不要提交密钥、原始正文或未脱敏材料。已有模型记录不足不代表从未运行过真实模型。

## 11. 冻结建议

**允许保留的结论**　正式角色入口已收敛，原文引用和合法操作复算可用，单运行多批次、两个脚本场景、基本事务回滚和现有模块回归通过。

**阻止冻结的条件**　H1 使不完整交付呈现成功。H2、H3 使已宣称的异常恢复在真实组件间失效。H4 影响唯一运行名额。H5、H6 影响回执可信性和历史保护。应逐项重放 §8 的独立负例，核对运行终态、原始失败原因、已提交工作数、观察归属、图边和资源释放，并补回 §7 中保留业务含义的关键测试。即使这些问题修复，真实模型能力仍需独立工件支持，旧功能退出和材料边界需明确签收。本次没有实施修复或新增仓库测试。
