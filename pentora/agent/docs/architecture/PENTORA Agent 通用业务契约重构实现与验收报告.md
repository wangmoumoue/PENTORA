# PENTORA Agent 通用业务契约重构实现与验收报告

2026-12-23 · 基线 `9232f78` · 对照《PENTORA Agent 通用业务契约与架构重构设计》v0.2

## 验收结论

**部分交付，不能按 v0.2 冻结三类 Agent 的通用执行接口。** 本轮交付目标来源记录、已提交工作与观察的只读视图、跨工作引用检查及文档回执校验的依赖整理。新结构回答“这份结果从哪里来、属于哪次工作、何时可以信任回执”。它不接受新的执行指令，也没有为自主渗透测试提供通用规划或工具执行能力。

现有任务、Engine、Session、Provider、资产和 Finding 服务继续按原有方式运行。数据库没有迁移，只有新 Goal 节点的 JSON 载荷增加可选出处。未修改原有测试断言。设计稿是工作区已有的未跟踪文件，本轮未改动。

## 实际修改清单

|位置|变化及原因|
|---|---|
|`pentora/agent/contracts.py`|新增只读 GoalSource、Goal、Intent、Observation、WorkResult。只保存已知归属和来源，不依赖模拟样本、工具或 Provider。区分正整数编号及允许为零的内容版本。|
|`pentora/agent/goals/models.py`|保留 GoalRef 导入名和原位置参数。候选经原有规则校验后保留任务原文位置、逐项目标范围别名及全局约束别名。等长屏蔽内嵌约束，避免原文位置偏移。|
|`pentora/agent/goals/agent.py`|回读检查原文、顺序、范围与约束，事务提交前和提交后分别比对目标交付内容。|
|`pentora/graphs/exploration/service.py`|initialize_goals_in 将可选 provenance 放入已有节点载荷。原有批次摘要包含整个载荷，来源也受回读一致性检查。|
|`pentora/agent/document_records.py`|集中原有文档事务、摘要、受控样本复算与回执验证。新检查包括布尔值冒充编号、跨工作复用调用编号及结果引用冲突。这个文件仍为文档专用。|
|`pentora/agent/planner/agent.py`、`planner/prompt.py`|改用共享事务及文档版本常量，去掉回读时对 Worker 模块的动态导入。提示词正文和版本保持不变。|
|`pentora/agent/worker/agent.py`、`worker/documents.py`|直接复用记录模块，不再从 Planner 实现导入事务或摘要。提交时带入待审核调用编号。保留原文档入口、消息和业务关联。|
|`pentora/agent/tests/test_record_contracts.py`|新增七项离线回归，含临时 PostgreSQL 集成、故障注入及只读契约测试。|

## 对象与核验含义

- Goal 绑定任务、运行、探索及目标节点。GoalSource 的 start、end 是任务 goal 字段的 Unicode 字符下标，左闭右开。引文直接从原文按区间取回。范围和约束编号只在同一份已审核输入内有意义。原文或别名映射脱离该输入后，不能凭编号重建授权。当前为每个目标保守保留全部任务约束。
- Intent 引用该 Goal、工作节点、发布活动和前置 Fact 编号。WorkResult 引用 Intent、结果 Fact、观察列表、资产和候选编号。只读对象在核验时构造，未创建第二份业务状态，也没有新增独立查询 API。
- Observation 保存调用编号、工作编号、工作内序号、状态和结果摘要。原始值仍由已有业务规则复算。失败观察不能证明业务结果。旧版未记录工作编号及序号时，这两项可共同缺省。新目录仍要求精确匹配。跨工作检查限于同一运行的可见文档快照。
- 数据来源和模型来源分开记录。即使模型来源标为 openai，也可能使用模拟传输。单凭该字段无法证明发生过真实推理。摘要用于一致性检查，不能证明外部事实真实性。

## 已运行的调用链

1. 本地应用通过 `server/engine.py` 的 assemble_engine 和 document_planner_factory 组装依赖。任务服务启动运行并在启动事务确认后放行。EngineRuntime 的 _planner 调用 GoalsAgent.goals。
2. GoalsAgent 在任务运行事务中读取配置与已有目标。已有合法批次直接回读，旧记录没有来源时返回空值。新批次在事务外通过 AgentSession 调用 Provider，程序检查候选并从任务原文计算出处。新事务复核输入后由探索服务写入目标、起始边及活动。写入返回缺少出处时回滚。提交后再独立回读，核对请求及全部目标，无须重发模型请求。
3. PlannerAgent.plan 经 _read 读取当前文档快照。document_transaction 复核任务、目录身份、目标和历史回执。_decide 沿用原有清单与模型接口。_commit 写入发布记录，_verify 复核后向 Engine 返回工作编号。
4. EngineRuntime._worker 将单项工作交给 WorkerAgent.check_with_control。工作上下文与 Session 按工作隔离。_read 使用已有只读文档视图，通过安全停靠点检查预算。该路径仍受固定文档业务规则约束。
5. Worker 的 _transaction 在任务事务内检查已有回执、待交付调用编号、输入摘要、观察及答案。原有服务在同一事务中处理合成资产、必要时的候选、Fact 及回执。已有交付仍按会话编号检查竞争。各工作分别提交，后续工作失败不会撤销已提交的其他工作。
6. Worker 在独立事务中确认结果。document_records.verify 对文档回执复算并生成只读 WorkResult。后续 Planner 快照也经过相同校验。Engine 收齐批次反馈后继续原有规划或结束流程。任务结算仍归任务模块负责。合成缺失记录只产生未确认、未验证的复核候选。

## 测试证据

使用项目虚拟环境、仅监听本机 Unix 套接字的临时 PostgreSQL、合成输入和离线模型替身。专项初跑覆盖 test_goals、test_goals_integration、test_planner、test_worker 和 test_document_tools，172 项通过。补充提交前跨工作编号检查后，独立执行 test_record_contracts，7 项通过。全量回归包含上述测试，计数不重复相加。

|新增测试|实际检查|
|---|---|
|test_goal_provenance 两组|馆藏作者与数量、样品批号与空白条目。使用真实 GoalsAgent 和探索服务、MockProvider 与模拟下游。检查持久化区间、别名、归属，拒绝错误引用、布尔下标及越界。用剥离字段的行副本检查旧格式读取。|
|test_offset_after_inline_rule|任务正文含内嵌约束时，后一个目标仍指向原文准确位置。|
|test_missing_source_rolls_back|在写入返回时注入丢失来源，确认整批目标、关联和初始化活动回滚，模型仅调用一次。|
|test_result_ownership|拒绝修改冻结视图、重复观察、跨工作引用、错误编号类型及结果引用前置事实自身。|
|test_verified_delivery|原有文档场景经真实三类 Agent 和 Engine、脚本式模型运行。两次发布产生三个结果，汇总引用前两项 Fact，工作和运行一致。|
|test_duplicate_call_across_batches|第二批冒用第一批调用编号。任务失败，仅保留前两份已提交回执。|

项目根目录运行 `.venv/bin/python -m pytest -q` 并输出 JUnit 统计，**487 项通过，耗时 87.66 秒**。Agent 231、双图目录 88、Engine 72、LLM 50、任务 38、其他 8。原有 test_ordered_delivery 用同步事件让两个工作同时进入读取，并分别指定两种完成顺序，检查汇总等待两份回执。原有模拟传输路径使用 httpx.MockTransport。临时 PostgreSQL 已停止，测试集群已清理。git diff --check 通过。

## 未满足的验收项

1. 新的馆藏和样品案例仅验证目标阶段。完整执行测试仍使用原有合成文档。Goals 的 DocumentCase、固定类别与提示词、Planner 的 DocumentCatalog 和候选清单、Worker 的文档工具及答案规则仍存在。将回执校验提取为共享函数并未消除这些依赖。
2. 公共对象仅覆盖可从现有记录验证的来源和关联。没有新增通用决策、工作生成、任意工具装配或跨场景执行协议。旧记录的兼容测试验证行解析，未使用生产历史库。
3. **真实模型调用 0 次。** 本轮禁止网络访问，未找到可用的本地模型权重及推理运行时。脚本与模拟传输覆盖流程和接口，不能证明模型会自主分解不同任务、选择工具或根据反馈调整计划。没有真实目标访问，也没有安全验证结论。
