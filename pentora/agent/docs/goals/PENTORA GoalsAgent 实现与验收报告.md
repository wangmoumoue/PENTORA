# PENTORA GoalsAgent 实现与验收报告

2026-12-23 · 对照 [GoalsAgent 架构设计 v0.1](PENTORA%20GoalsAgent%20架构设计.md) · 基线 8ff09a3

## 1. 本次交付及适用范围

已在受控合成文档范围接通真实模型、严格结构校验、运行授权复核、开放目标整批提交、回执核验和模拟下游。真实模型全链路样本分别产生 1 个和 2 个目标，每个目标均有从唯一原点出发的 spawns 边。两次任务的执行状态均为 completed，三项目标仍为 open。completed 仅表示预设模拟批次结束。

运行通路需要显式装配。原先不传工厂的应用仍不会自动访问模型。数据库结构、默认单任务模式、Engine 核心循环、既有 LLM 协议和原有测试断言保持不变。本次没有实现真实 Planner、Worker、Main、模型自动工具选择或自主执行循环。

## 2. 修改清单

| 文件 | 变化 |
|---|---|
| [core/models.py](../../core/models.py)、[core/session.py](../../core/session.py)、[core/transcript.py](../../core/transcript.py) | 扩展受控来源与 authentication、permission、upstream 错误码。当前会话模式表按来源配置 Provider 和合成能力。核对请求号、来源和配置号，真实调用使用临时会话，原文件存储仅收 Mock |
| [goals/__init__.py](../../goals/__init__.py)、[goals/models.py](../../goals/models.py) | 增加经审核输入 DocumentCase、严格 GoalBatchDraft、不可变 GoalRef、GoalError、引文和覆盖校验 |
| [goals/prompt.py](../../goals/prompt.py) | 固定系统模板与用户数据分离。范围仅传别名和 S 编号，操作限制用 C 编号，允许任务正文中包含已登记的独立限制子句。可选资产统计按类型排序 |
| [goals/agent.py](../../goals/agent.py) | 单运行实例，持有公共服务和创建函数。按需建立临时 Session，负责读取、候选验证、事务组织、取消和提交结果复核 |
| [tasks/service.py](../../../tasks/service.py)、[tasks/repository.py](../../../tasks/repository.py) | 新增 goal_inputs_in 和 goal_inputs，在原运行事务内读取当前任务和模型配置的非密钥字段，对范围、关联公司规则、约束及配置行加共享锁并复核 |
| [exploration/service.py](../../../graphs/exploration/service.py)、[exploration/store.py](../../../graphs/exploration/store.py) | goal_batch_in、initialize_goals_in 和配套查询。校验根、整批节点、来源、版本、内容、边及回执。在同一连接写入，不自行提交外层事务 |
| [server/app.py](../../../server/app.py)、[server/engine.py](../../../server/engine.py) | 新增可选 goals_factory，复用应用依赖。document_goals_factory 绑定角色与下游，approved_openai_provider 固定受信任的配置，Planner 适配器在每次交接前重验。结算摘要区分模型和下游来源 |
| [test_goals.py](../../tests/test_goals.py)、[test_goals_integration.py](../../tests/test_goals_integration.py) | 新增候选、传输、运行和数据库测试。沿用现有 pytest 目录和原 Mock 夹具，无新依赖 |
| [Agent 文档索引](../README.md)及本文 | 补充验收入口和可复核证据 |

## 3. 运行方式、对象关系与执行链路

**装配。** 调用方在可信边界准备审阅过的合成目标、描述、范围别名及对应的批准规则和限制。不要根据未知请求自动制作 DocumentCase。显式选择 mock 或 openai，并提供在本次循环里创建独占 Provider 的函数和预设下游构造函数。将 document_goals_factory 的结果传给 create_app 的 goals_factory。它与旧 agent_factory 互斥。真实端点、模型和密钥文件由装配方指定，应用不从任务文字、数据库密钥字段或环境回退读取凭据。受控真实路径还要求任务指定存在且匹配的 openai 配置。原 Mock 使用本地剧本，无密钥需求。

**启动。** TaskManager 仍管理唯一运行名额。同步工厂获得任务、探索、运行号和 RuntimeConfig，通过延迟绑定借用应用唯一的 TaskService、ExplorationService 和 AssetService。构造角色阶段不发请求。启动事务提交后，原 EngineControl 放行，EngineRuntime 的 Planner 协程先验证授权，再等待 goals 方法。一个实例只允许同一循环串行使用。

**读取和分解。** 第一次 run_transaction 内锁定当前任务，重查运行号、状态、探索、配置、已批准范围以及约束。探索服务检查唯一 origin 和旧目标。任务内容必须与审核文本一致。释放事务后独立读取可选的任务资产计数，失败或预算不足时舍去。使用临时 AgentSession 和既有非流式接口发送一次请求。Mock 测试可由装配方显式指定一次 document_lookup。真实角色不使用该合成工具或历史文件。没有自动纠正、供应商切换或静默重发。

**校验。** 响应必须先通过 Provider 的严格 JSON 对象验证。角色再核对目标数量 1 至 8、每项 1 至 512 字符、原文引用、顺序、重复、范围引用、规则类型、遗漏及复核标志。文档类别为核对、计数、汇总和其他。合成文档不接受模型填入漏洞分类。允许明确的读取过程省略，明显缺项、分类冲突及对规则的改写会阻断整批。实际权限仅由任务服务认定。Goals 没有授予权限、写入 task_scope 或更新 task_constraints 的路径。

**事务。** 关闭 Session 和本次 Provider 后，第二次 run_transaction 复核快照。按顺序创建目标与起始边，提交前写一条 goals_initialized 活动。metadata 保存任务及运行编号、请求号、来源、模板版本、输入指纹、原点、目标编号、版本、载荷摘要和四项用量。没有重复写每个目标的用量。任一节点、边、必要回执或提交前复核失败，整批回滚。真实来源节点 origin 为 goals，Mock 为 mock。原文目标保存在获准的任务及目标载荷中，不在普通运行审计重放输入。

**确认与交接。** 提交后在独立短事务核对同一运行、请求号、内容、状态、版本和所有起点边。响应丢失时也按此路径核对，不能确定则阻断下游。确认后才发布有序引用及兼容的文本元组。首次计划和等待后唤醒均重读引用，不再次调用模型。对照 Planner 继承原 MockPlannerAgent，替换其仅接受旧单条固定文本的入口，核对预设元组和当前引用，再返回预设编号。原 MockWorkerAgent 仅处理这些编号。模拟编号不由模型生成，也不代表真实工作或检查证据。

**取消。** 模型调用沿用既有 Provider 的截止与清理。数据库线程通过可等待句柄和取消标记收口，取消等待不会提前释放运行。提交前观察到取消则回滚，提交胜出后保留已确认记录但不再交付。普通暂停沿用 Engine 的关门排空机制，恢复不重做模型调用。错误状态通过受控类别交给运行摘要。需要人工复核时使用角色阶段 review 和错误码，现有引擎以失败收口，没有新增任务状态。

## 4. 测试结果

自动测试使用项目虚拟环境、私有临时目录和 PostgreSQL 16.2 临时簇，仅开放本地 Unix 套接字。测试夹具独立建库并在结束后清理。并发测试使用事件、Future 和实际事务边界控制先后。自动套件不读取真实凭据。以下数字按测试用例统计，全量已含专项。

| 类型 | 结果与范围 |
|---|---|
| Core 与 LLM 初次适配回归 | 93 项通过，保持已有断言 |
| Goals 专项 | 70 项通过，7.37 秒。包括 31 项候选及协议测试、39 项运行与业务测试 |
| 最终项目全量 | **369 项全部通过，54.48 秒**。原有 299 项与本次 70 项，未跳过测试 |
| 真实模型 | 另行显式执行 4 次。前两次通过临时 Core 会话及候选校验，后两次走完整 Engine 和真实图服务。均未加入自动回归 |

**第一次全量失败及处理。** 当时 366 项通过、1 项失败。单独复现 test_asset_context_and_local_projection 后确认，AssetStore.register 会调用 ensure_root，将根域和子域同时关联到任务。新增剧本原本只预测子域，导致严格消息匹配失败。修正夹具为两种资产各 1 条，增加直接断言，并让模型输入按类型名排序。未更改资产登记规则，也未放宽旧测试。随后单独复测通过，并增加启动事务回滚与提交前取消两项测试。

### 4.1 G01 至 G15 对照

下表用例省略 test_ 前缀。真实模型的文字核对单列在下一节。

| 编号 | 用例或检查 | 实际观察 |
|---|---|---|
| G01 | roundtrip、真实全链路 | 单目标和双目标均对应唯一原点、等量边、开放状态，连续运行资源被释放 |
| G02 | semantic_vectors、reject_partial_or_misclassified | 同一文档两项交付保持两项，多文档一份汇总保持一项。顺序正确，空标签未伪造 |
| G03 | invalid_batch、rejected | 未知字段、错误布尔、重复、空、过量、无效引文及半有效批次被拒绝。无部分写入 |
| G04 | explicit_rule_in_goal、invalid_batch、asset_context_and_local_projection、rejected | 登记资产不能弥补批准缺失。额外指令、遗漏规则、冲突和虚构引用被拒绝，批准规则保持不变 |
| G05 | inflight、previous_and_changed_goals、explicit_rule_in_goal | 描述被编辑、新限制未登记或已有人工目标时无新提交。旧记录保留 |
| G06 | core_transport、rejected、原 Core 容量回归 | 核对消息角色顺序、容量、截断及非法结构。容量不足时未进入 complete |
| G07 | core_transport、mixed_audit、operator_config_is_pinned | 官方 SDK 模拟传输覆盖 JSON Schema 及 JSON 对象、401、403、503，检查原错误类别、请求编号、来源、用量和客户端关闭 |
| G08 | uncommitted_start_has_no_model_call、gate_and_first_authorization、inflight | 启动回滚或首次授权失效无模型请求。等待时撤销授权无目标、无派发 |
| G09 | origin_integrity、batch_rollback | 错探索、无根、重复根均拒绝。第二节点、第二条边和活动写入异常均整批回滚 |
| G10 | parallel_initialization、previous_and_changed_goals | 同实例并发拒绝。两个实例竞争只提交一批，已确认实例可复核复用。人工并发写、伪造来源和重复凭据均阻断 |
| G11 | receipt_race、cancel_before_commit | 确认丢失后独立读回。复核不可用不交付。提交前取消无新记录，提交后取消保留一批完整数据 |
| G12 | inflight、roundtrip、cancel_before_commit | 模型等待期间暂停恢复、预算归零、停止和关闭均收口。确认线程和事件循环退出，未重发 |
| G13 | roundtrip、previous_and_changed_goals | 等待及唤醒只分解一次，编辑或删除后不再派发。模拟结束保留目标 open |
| G14 | mixed_audit、rejected、全量回归 | 缺模型配置拒绝。混合模式分列目标来源和下游来源。合成敏感标记未出现在受测普通日志和运行摘要中 |
| G15 | 显式真实请求和完整应用运行 | 两种合成样本两次验证均通过结构和语义对照，详情如下 |

### 4.2 严格区分三种模型证据

- **模拟模型**使用 MockLLMProvider 和精确匹配的 MockScript。可复现错误、截断、等待和取消。预设回复不能证明真实模型理解语义。
- **模拟传输**使用 OpenAIProvider、真实 SDK 序列化及 httpx.MockTransport。验证响应参数和异常分类，未连接外部模型。数据库中 openai 表示适配器类型，不能仅靠该值判定真实出网。
- **真实模型**使用显式配置的 DeepSeek OpenAI 兼容服务及 deepseek-flash，发送相同的两份已核对合成任务。未向模型发送实际范围值、图明细、凭据正文或真实文档。全链路另用私有临时 PostgreSQL 实例，任务指向明确模型配置。没有连接文档所标识的任何目标。

| 真实路径 | 样本 | 输入 Token | 输出 Token | 缓存读取 | 客户端关闭 |
|---|---|---:|---:|---:|---|
| Core 和候选校验 | 单目标 | 418 | 491 | 0 | 已确认 |
| Core 和候选校验 | 双目标 | 422 | 548 | 128 | 已确认 |
| Engine、任务、图服务及模拟下游 | 单目标 | 418 | 464 | 256 | 已确认 |
| Engine、任务、图服务及模拟下游 | 双目标 | 422 | 379 | 256 | 已确认 |

缓存写入未返回，保留未知。两次完整运行分别只有一次模型请求，Planner 各收到一次 start，Worker 分别收到预置编号 1 和编号 1、2。图服务分别读回一条和两条目标及对应边，目标来源为 openai，运行名额均释放。

### 4.3 目标分解语义逐项核验

以下按返回原文逐项对照，供项目人员复核。核对由本次开发助手完成，尚无独立人工签字。两条任务均限定在“合成文档库”，明确“禁止修改原件”。两轮验证的交付文本和分类一致。

| 合成输入 | 实际交付物和分类 | 核验判断 |
|---|---|---|
| 读取合成文档A，核对文档A的标题是否存在。 | 核对文档A的标题是否存在（核对） | 保留一个可核验问题，读取属于过程，未生成额外工作，也未声称标题存在 |
| 核对合成文档A的标题是否存在；统计合成文档B的章节数量。 | ① 核对合成文档A的标题是否存在（核对） ② 统计合成文档B的章节数量（计数） | 两个对象、动作和交付均对应原文，顺序正确。未虚构章节数，未生成授权或完成结论 |

两条回复均通过 S1 范围和 C1 拒绝规则的完整匹配。真实样本量仅两种，不据此估计泛化准确率。涉及人工审核的现有目标合并、歧义判定和跨运行继承没有自动化放行。

## 5. 剩余限制与验收意见

1. **已有 Goal 的保守复核保留为后续事项。** 只有当前运行完整、唯一且通过核对的批次可以复用。已有人工、旧运行、来源不明、被修改或缺边的目标需人工处理。不会自动合并、覆盖或补建。后续需设计明确的人工选用和版本确认流程。
2. 合成输入必须由可信装配方预先提供。首版以中文原文摘录、明确子句及规则别名验证语义，描述只接受逐行登记的别名和限制。复杂改写、隐含限制、近义去重及多语种语义仍需人工核对。限制词检查不能承担通用授权判定。
3. 当前批次唯一性依赖任务锁、内部活动凭据与业务写入路径。无数据库级专用唯一约束。两个独立实例可能各发一次模型请求，不能承诺模型恰好计费一次。业务事务回滚不撤销已发生的模型用量。
4. 真实会话无文件恢复、无外部工具。当前无自动重试、模型轮换或持久化自主规划。真实模型结果不等于真实执行。阶段性可以保留现有接口进入人工评审，验收范围限授权的本地合成文档及固定下游。
