# PENTORA Agent Session 与轻量工具接口架构设计

2026-12-21 · v0.1 人工评审稿 · [ARTEX 与 Norma 源码剖析](ARTEX%20Session%20模块源码剖析.md)

**建议首版只增加一个短生命周期的 AgentSession 和一个仅供合成测试使用的 MockTool 目录。** 角色明确提交一次输入，Session 在当前协程内组织消息、可选地读取一份获准的固定样本、等待至多一次模型请求，最后返回不可变结果。没有自动续轮、模型自主调用工具或独立后台循环。

这份提案解决两个具体问题。第一，同一 Worker 同时处理文档甲和乙时，如何共享模型客户端又保证两份文档的历史、权限和用量彼此隔离。第二，模型返回合法 JSON 后，谁负责核对它是否属于本次工作，谁决定能否写入业务记录。下文以这两个问题为主线。

## 1. 已有基线与证据

本地 PENTORA 工作树 HEAD fb1eb39。P/ 代表仓库根目录。**已有**表示从当前源码或原验收记录核对到的行为。**建议**是本轮待评审的契约。**延期**不计入首版验收。以下没有对现有代码、数据库或已验收接口作修改。

| 已有边界 | 源码及验收依据 | 对设计的约束 |
|---|---|---|
| 应用共享 Engine、任务服务和双图服务，工厂同步装配组件 | [P/pentora/server/app.py:37-62](../../../server/app.py#L37-L62)、[P/pentora/server/engine.py:76-98](../../../server/engine.py#L76-L98)、[P/pentora/tasks/service.py:171-192](../../../tasks/service.py#L171-L192) | agent_factory 目前只收到任务号、运行号和两个图服务。不能假定已获得 Provider、完整运行配置或异步释放回调 |
| 独立运行线程、一个规划循环、多个工作循环 | [P/pentora/engine/runtime.py:55-103](../../../engine/runtime.py#L55-L103)、[P/pentora/engine/runtime.py:195-260](../../../engine/runtime.py#L195-L260)、[P/pentora/engine/models.py:9-59](../../../engine/models.py#L9-L59) | 一个 Worker 实例可被多个协程调用。同一工作循环还能先后处理不同工作。局部历史必须按调用分配 |
| 提交后放行、暂停排空、恢复与授权复核 | [P/pentora/engine/runtime.py:112-194](../../../engine/runtime.py#L112-L194)、[P/pentora/tasks/service.py:226-240](../../../tasks/service.py#L226-L240) | Session 不持有 gate、工作队列和任务计时器，不绕过准入，也不能自行唤醒任务 |
| 业务级 Mock 按运行发布 GoalRef 和只读工作映射 | [P/pentora/engine/tests/mocks/documents.py:15-62](../../../engine/tests/mocks/documents.py#L15-L62)、[P/pentora/engine/tests/mocks/documents.py:71-133](../../../engine/tests/mocks/documents.py#L71-L133)、[P/pentora/engine/tests/mocks/documents.py:155-184](../../../engine/tests/mocks/documents.py#L155-L184) | 目标和工作身份来自业务服务。模型只能返回待验证数据 |
| Main 在测试应用自己的循环受理请求 | [P/pentora/engine/tests/mocks/main.py:14-43](../../../engine/tests/mocks/main.py#L14-L43)、[P/pentora/engine/tests/mocks/main.py:45-135](../../../engine/tests/mocks/main.py#L45-L135) | 继续保留票据归属、每任务占用、局部等待超时和取消确认，不能由 Session 抢占 |
| 模型入口及释放已实现 | [P/pentora/llm/provider.py:10-16](../../../llm/provider.py#L10-L16)、[P/pentora/llm/provider.py:51-117](../../../llm/provider.py#L51-L117)、[P/pentora/llm/provider.py:118-200](../../../llm/provider.py#L118-L200) | 直接借用 LLMProvider。并发许可、请求截止、在途登记、超时分类、子操作取消与客户端关闭继续由 Provider 处理 |
| 协议以文本消息和可选输出类型为主 | [P/pentora/llm/models.py:64-113](../../../llm/models.py#L64-L113)、[P/pentora/llm/models.py:132-139](../../../llm/models.py#L132-L139)、[P/pentora/llm/openai_provider.py:73-111](../../../llm/openai_provider.py#L73-L111)、[P/pentora/llm/openai_provider.py:113-132](../../../llm/openai_provider.py#L113-L132) | Message 支持 system、developer、user、assistant。没有工具角色，OpenAI 适配器拒绝原生工具调用块。首版不新增工具消息协议 |
| 记录与业务写入有各自边界 | [P/pentora/tasks/service.py:51-62](../../../tasks/service.py#L51-L62)、[P/pentora/graphs/exploration/service.py:228-241](../../../graphs/exploration/service.py#L228-L241)、[P/pentora/pentora_sql/schema.sql:65-83](../../../pentora_sql/schema.sql#L65-L83)、[P/pentora/pentora_sql/schema.sql:458-462](../../../pentora_sql/schema.sql#L458-L462) | main_sessions 记录分段，activity 可以保存活动，现有人工入口只写 note。均不能直接当作通用模型历史或工具审计写入口 |

### 1.1 对已验收设计的继承

- [Agent 详细架构设计第 2 节](../architecture/PENTORA%20Agent%20详细架构设计.md#L22-L72) 分开运行身份、角色、调用局部数据和业务记录。第 3 至 6 节规定各角色的返回语义，本稿仅在角色内部插入一个可替换的消息处理步骤。
- [MockAgent 2.0 验收矩阵](../mock/PENTORA%20MockAgent%202.0%20实现与验收报告.md#L57-L78) 已有并发、暂停、回滚、迟到回执和只读会话证据。A14 控制前置条件仍未完整解决。新 Session 不授予 Main 操作任务的能力。
- [LLM 模块验收报告](../../../llm/docs/PENTORA%20LLM模块实现与验收报告.md) 已区分独立测试、DeepSeek 实际请求和未来装配。Provider 能用，不等于已经在 EngineRuntime 或 Main 中创建。首版 Session 验收只注入 MockLLMProvider。
- [ARTEX 剖析第 3 至 7 节](ARTEX%20Session%20模块源码剖析.md) 提供历史、轮数、权限和角色生命周期的对照。PENTORA 选择显式提交、单次请求和成功后提交历史，避免移植隐式重试、文件续写与自动工具循环。

## 2. 组件分工与目录建议

### 2.1 同一任务里的对象关系

| 单位 | 作用域、创建者及其拥有的状态 | 不承担的责任 |
|---|---|---|
| TaskRuntime / EngineRuntime，已有 | 任务层和 Engine 创建，控制一个活动运行、生命周期、准入、暂停和工作协程 | 不逐条拼装模型消息 |
| 角色实例，已有 Mock，真实角色延期 | 按运行装配 Goals、Planner、Worker。用户入口另由应用持有。借用公共服务与 Provider，决定输入和结果是否符合业务 | 不把某份文档的当前消息、请求号和回执存在共享 Worker 上 |
| AgentSession，建议 | 在角色的一次业务调用内部创建。只属于一个事件循环、固定身份和一种授权上下文，串行接收有限次提交 | 不取任务、不派发工作、不写图、不打开或关闭模型客户端 |
| 一次提交，建议 | 从通过准入到成功、失败或取消完成。拥有本次输入、序号、可选工具调用和一份暂存消息 | 不代表任务状态变更或数据库提交 |
| LLMProvider，已有 | 实例所有者在对应事件循环创建。同一循环中的多个 Session 可以借用 | 不读取角色历史，不决定业务授权，不保证跨调用幂等 |
| 单个模型请求，已有 | 每次由 Session 创建新的 LLMRequest 和 CallContext。Provider 管理请求的排队与执行 | 不对应持久化工作记录，也不自动续接下一次请求 |
| MockTool，建议 | 角色显式选择已注册的合成样本能力，Session 校验后调用。共享不可变声明，每次独立产生结果和审计 | 无文件、网络、数据库、系统命令、动态加载或任意代码执行能力 |
| 持久业务记录，已有 | 调用方通过任务、探索、资产、Finding 服务读写。生命周期可以长于任一运行 | 不能用会话缓存代替已提交的记录 |

**对象数量示例。** 一次运行装配一个 Worker，两个工作循环同时进入 check，各自创建 Session A 和 B。两者可借用同一个运行 Provider。若其 max_in_flight 为 1，会有两份业务执行上下文和至多一份正在使用模型许可的请求。独立 Main 回合使用应用循环自己的 Provider，既不占 Worker 名额，也不消费运行 Provider 的许可。依据见 [P/pentora/engine/runtime.py:234-260](../../../engine/runtime.py#L234-L260)、[P/pentora/llm/provider.py:51-68](../../../llm/provider.py#L51-L68)、[P/pentora/llm/provider.py:118-150](../../../llm/provider.py#L118-L150)。

### 2.2 建议目录

| 位置 | 内容 |
|---|---|
| pentora/agent/__init__.py | 仅导出 Session、提交值、结果、快照和错误等稳定接口。导入无副作用 |
| pentora/agent/session.py | AgentSession、提交顺序、临时历史与计量、退出检查。首版放在一个文件 |
| pentora/agent/models.py | 不可变的归属、输入、结果和统计数据。复用 llm 包已有值对象 |
| pentora/agent/mock_tool.py | 固定 MockTool 声明、受限注册与查找、权限判断、回执和审计字段。仅由合成测试显式引入 |
| pentora/agent/tests/ | 组件测试、合成剧本和可控同步事件。后续实现时加入 [P/pytest.ini:1-4](../../../../pytest.ini#L1-L4) 的默认收集范围 |
| pentora/agent/docs/ | 本稿、角色分析和评审材料 |

新增目录与文件仅为建议。依赖方向为角色调用 Session，Session 依赖现有 llm 契约和显式提供的合成目录。llm 不导入 agent，Session 不反向导入 server、engine、tasks 或图仓储。没有 SessionManager、AgentManager、全局 Session 表或第二个事件循环。

## 3. 公共数据对象与接口建议

本节所有 Session 字段均为建议。已经存在的 LLMRequest、Message、LLMResponse、CallContext 和 TokenUsage 直接复用，定义见 [P/pentora/llm/models.py:15-35](../../../llm/models.py#L15-L35)、[P/pentora/llm/models.py:47-113](../../../llm/models.py#L47-L113)。

### 3.1 SessionScope 与实例状态

| 字段 | 类型或约束 | 含义与持有原因 |
|---|---|---|
| session_id | 本地唯一短标识 | 区分两个内存对象，允许测试显式提供确定值。不得包含消息、凭据或路径 |
| role | goals、planner、worker、main | 限定当前操作的角色及允许使用的合成能力，不接受模型修改 |
| task_id、run_id | 正整数。执行角色必须有运行号，独立 Main 可无运行号 | 由可信调用方提供。与业务归属关联，不能拿它们自行越权查询 |
| exploration_id | 已验证时填正整数，否则为空 | 现有四参数工厂不直接提供探索号。不得为填充字段越过服务自行查库 |
| work_id | Worker 必填的正整数 | 与已发布的工作引用匹配。不同工作不得共用历史，其余角色为空 |
| segment、turn_id | Main 使用非负分段及当前回合票据 ID | 控制旧回合隔离。业务 turn_id 与 Session 内的提交序号分开 |
| provider、owner_loop | 借用的 LLMProvider、创建时实际运行的事件循环 | 构造者负责确保两者同循环。跨循环入口立即拒绝，不能跨线程传递客户端 |
| initial_messages | 只读 system / developer 消息元组，可空 | 调用方一次性准备。历史中不重复添加这些消息 |
| max_turns、max_context_bytes | 均为正整数，建议默认 1 次、64 KiB | 前者限制已受理提交，后者按本次模型输入各条 content 的 UTF-8 字节和限制请求。字节上限仅用于本地内存控制，不是模型上下文 Token 值 |
| tools、allowed_names、allowed_documents | 可选只读目录和权限快照，默认全部为空 | 仅合成模式显式启用。绑定到角色与当前样本，不能从模型返回中扩大集合 |
| state、accepted、history | idle、busy、closing、closed，受理次数，只读成功回合序列 | 执行中不允许再次提交。历史只存已经完整收到的消息对，不保存运行对象 |
| usage、audit | 分项计量和有界的脱敏事件序列 | 与成功历史分开，失败也可能产生真实用量，拒绝和取消也应留痕 |

**范围校验。** 角色、任务和调用身份在创建后冻结。正整数不接受布尔值。容器递归复制或转换为不可变值。只包装外层可变映射不足以保护共享内容。Session 不持有任务服务、模型密钥、完整配置行、数据库连接、未提交事务或可执行回调表。样本输入的不可变约定可对照 [P/pentora/engine/tests/mocks/documents.py:21-44](../../../engine/tests/mocks/documents.py#L21-L44)。

### 3.2 TurnInput、TurnResult 和快照

| 数据 | 字段 | 接口含义 |
|---|---|---|
| TurnInput | text | 当前用户级输入，必须是非空文本。角色负责准备，调用者不能伪造系统角色 |
| TurnInput | output、max_output_tokens | 可选的受信任 Pydantic 输出类型和本次上限，原样交现有 Provider 校验。不得用外部字符串动态解析类型 |
| TurnInput | context | 可选现有 CallContext。缺省生成新编号。提供时沿用合法的 request_id 和当前循环的绝对截止，便于固定剧本匹配 |
| TurnInput | mock_call | 最多一个预先指定的合成样本调用。无值时完全跳过工具路径 |
| TurnResult | session_id、sequence、request_id | 内存会话、受理序号和模型尝试身份。不同工作不得复用同一关联号 |
| TurnResult | response、tool_receipt | 完整 LLMResponse 与可选的只读工具回执，不重复定义解析对象、耗时或 Token 四项 |
| TurnResult | outcome | completed 或 truncated。只有未截断且完整校验通过的响应能追加历史。角色仍须另行验收业务内容 |
| SessionSnapshot | state、accepted、completed、attempts、usage、audit | 返回调用时点的只读副本，默认不含正文、样本参数或凭据。completed 表示已追加的回合数 |
| SessionError | code、stage、session_id、sequence、request_id | 仅描述 Session 与工具边界错误，未受理时序号为空。已分类的 LLMError 保留原类型及用量，取消保留原生取消语义 |

**编号规则。** 本地测试显式给定会话和请求编号，普通使用让 CallContext 生成编号。一个 Session 在其有界生命周期内拒绝再次受理相同的请求编号。跨 Session 的在途冲突仍由 Provider 检查，跨运行持久幂等性不由任何一个编号保证。已有保护见 [P/pentora/llm/provider.py:80-117](../../../llm/provider.py#L80-L117)。

### 3.3 实例方法的自然语言契约

| 能力 | 调用者提供什么 | 返回及状态变化 |
|---|---|---|
| 创建 | 在运行循环内传入冻结归属、借用的 Provider、可选初始消息和限制。合成测试显式提供目录与许可 | 初始 idle。无模型请求，无网络访问，无常驻协程 |
| run_turn | 提交一份 TurnInput，调用者直接等待 | 受理后进入 busy。至多一次 MockTool、一次 Provider 请求。返回 TurnResult 或抛出分类错误，清理后回到 idle 或完成关闭 |
| snapshot | 不接收业务 ID，调用者已持有对象 | 同循环读取计量、状态和脱敏审计。忙时只能看到已提交的历史数量，不暴露暂存内容 |
| history | 所有者显式读取当前实例 | 返回已完成消息的不可变元组。仅供同一业务调用内部使用，不对外提供任意会话查询，关闭后清空正文 |
| aclose | 由创建者在相同循环等待。可以由外部所有者与正在运行的回合并发请求关闭 | 禁止新的提交，等待在途退出，清除历史、初始消息和样本引用。重复关闭共享退出确认。只保留脱敏统计，不调用 provider.aclose |

首版不提供历史导入、跨进程恢复、任意切换角色或 Reset。换工作、任务、分段或权限范围必须创建新对象。Session 没有独立的运行、暂停、恢复和终止任务接口。

## 4. 一次提交的顺序、取消与失败

### 4.1 正常路径和历史提交点

1. **上层准入。** Engine 已经完成本次工作放行，或者 Main 已经占用合法票据。调用方核对任务、运行、目标和工作归属，准备不可变输入。此时不持有数据库事务。已有准入见 [P/pentora/engine/runtime.py:171-218](../../../engine/runtime.py#L171-L218)、[P/pentora/engine/tests/mocks/main.py:59-83](../../../engine/tests/mocks/main.py#L59-L83)。
2. **受理。** Session 检查循环、状态、基础参数、重复编号和剩余次数。在第一次异步等待前同步设置 busy、占用一个序号。并发第二次提交立即返回 busy，不排队。未通过受理的调用不耗次数。
3. **可选样本读取。** 只有受信任的提交对象带有预置 mock_call 才查询目录。按第 5 节先校验再返回固定结果。工具拒绝或异常终止本轮，禁止继续向 Provider 提交。接受后失败也占用本轮次数。
4. **暂存模型输入。** 依次放入固定初始消息、已完成的用户与助手消息对、本次用户消息。可选样本投影作为本次用户消息中明确标记的数据段。只包含白名单字段。按字节上限检查整个输入，超限拒绝，不静默截断或丢掉旧消息。
5. **请求与回收。** 将完整消息、输出类型和上限封装为 LLMRequest，直接等待 provider.complete，传入同一 CallContext。此时记录一次 attempts。调用者的绝对截止已经到期时不应继续发出请求。Session 不创建第二份任务预算、超时器、信号量、客户端或请求线程。
6. **检查反馈。** 验证返回 request_id 和场景允许的 source，登记可归属的用量。结构由 Provider 校验，Session 不第二次解析 JSON。若文本因 length 截断，返回带 truncated 的结果，只记计量和审计，不进入后续上下文。结构化截断按 Provider 的 invalid_output 失败处理。见 [P/pentora/llm/provider.py:142-178](../../../llm/provider.py#L142-L178)。
7. **发布。** 在没有异步等待的同一步骤内检查仍在本轮且未进入关闭，再一次性追加实际送出的用户消息与助手原文，增加 completed，返回结果。角色做业务核对及必要的独立写回。若上层拒绝业务内容，关闭该短会话，禁止把这份内容当作下个工作的已确认事实。
8. **退出。** 最终路径清除暂存引用，通知等待关闭的所有者。任何已受理的回合都有一个结束事件。历史提交只对本实例内存有效，不能代替业务服务的事务提交。

### 4.2 轮数和计量

| 计数 | 何时增加 | 限制 |
|---|---|---|
| accepted | 通过入口检查时 | 达到 max_turns 后后续提交被拒绝。工具拒绝、模型失败和取消都不返还次数 |
| attempts | 真正调用 complete 前一次 | 包含 Provider 在准入等待中超时的尝试，不等于发往远端的 HTTP 次数 |
| completed | 完整消息对发布时 | 不含拒绝、取消、结构失败和截断。绝不等同 Engine.completed |
| 各项 Token 已知小计与缺失次数 | 每个 Provider 尝试只结算一次，分别处理输入、输出、缓存读、缓存写 | 成功取 response.usage，已分类失败取 LLMError.usage。取消无回执按未知登记。未尝试模型的工具拒绝不产生模型计量 |

例如第一轮输入 12、输出 4、缓存读 3，第二轮结构失败已知输入 8、输出未知。会话保留一个成功消息对，输入已知小计 20，输出已知小计 4 且缺失一次。缓存读取独立列示。不能把缓存读再加到输入中，不能把未知当作零。现有计量定义见 [P/pentora/llm/models.py:15-36](../../../llm/models.py#L15-L36)、[P/pentora/llm/openai_provider.py:113-129](../../../llm/openai_provider.py#L113-L129)。

### 4.3 异常与资源所有权

| 触发条件 | 处理和可观察结果 |
|---|---|
| wrong_loop、closed、busy、turn_limit、重复编号 | 在入口拒绝，不修改历史，不进入工具或 Provider |
| 上下文过大、工具不允许、参数不合法 | 返回 SessionError 及稳定阶段码。工具有独立拒绝事件，业务层决定是否结束本次工作 |
| Provider 超时、限流、协议失败、拒答、结构不符 | 直接传播已脱敏 LLMError，准确保留阶段和用量，不自动重试、改模型或返回空成功 |
| 请求编号、来源不匹配 | 返回关联错误，不公开异常正文，不接受错误归属的计量。对应尝试计量记未知 |
| 调用方取消 | 保持同一协程的取消传播。等待 Provider 在途子操作实际退出后，再撤销临时输入、记录取消并继续向上抛出 CancelledError |
| aclose 与 run_turn 竞争 | aclose 先将状态变为 closing，仅等待退出事件，不取消调用者整个协程。需要立即中止时由角色所有者取消自己的回合操作。关闭先发生则丢弃迟到内容，已收到的可归属计量保留。发布先完成则关闭不撤销已交付的结果 |
| 关闭等待本身被取消 | 标记仍为 closing，不重新开放。回合 finally 负责最终清理和发出完成信号，所有者可再次等待。禁止让正在执行的回合等待自己的关闭 |
| 业务写入失败 | 角色处理事务、回滚或复查，不自动重发模型。已经产生的模型用量不会随数据库回滚消失 |

**同步选择。** Session 仅需所属循环内的 busy 标记、当前序号和退出事件。模型调用直接等待现有 Provider，不能在 Session 另起一个长期协程。跨线程的停止通过原有 EngineControl 和 EngineRuntime 传递。原有取消确认见 [P/pentora/llm/provider.py:92-117](../../../llm/provider.py#L92-L117)、[P/pentora/llm/provider.py:126-141](../../../llm/provider.py#L126-L141)、[P/pentora/llm/tests/test_provider.py:87-139](../../../llm/tests/test_provider.py#L87-L139)。

## 5. MockTool 的最小接口

### 5.1 调用权从哪里来

**建议。** 首版只有受信任的本地测试装配方能够提供工具表和固定样本。角色明确选择本轮是否读取一个样本。工具只返回固定数据，不接收任意函数、路径、URL、脚本、命令或可变连接。模型返回的名称、JSON 字符串或文本要求都不触发下一次调用。没有工具调用的角色传空目录或不传目录。

**依据。** 当前 [P/pentora/llm/models.py:64-88](../../../llm/models.py#L64-L88) 的 Message 没有 tool 角色，[P/pentora/llm/openai_provider.py:121-129](../../../llm/openai_provider.py#L121-L129) 会拒绝含工具调用的回复。[P/pentora/llm/mock.py:30-59](../../../llm/mock.py#L30-L59) 按请求 ID 和完整请求比对剧本。首版只用该离线路径验证模型与合成结果的交接。既不修改 Provider 协议，也不将合成数据伪装成原生工具结果。

### 5.2 声明、参数与回执

| 值对象或字段 | 类型及含义 | 限制 |
|---|---|---|
| MockTool.name | 固定短名称，例 document_lookup | 小写 ASCII 字母开头，只含字母、数字、下划线，精确匹配。未知名称拒绝 |
| description | 描述可查询的合成文档字段 | 用于本地查阅。不能包含凭据、正文或外部操作说明 |
| input_type、result_type | 调用代码提前定义的严格结构类型 | 参数和返回都校验，禁止额外字段与隐式类型转换。外部只可提供数据 |
| fixtures | 从领取时已确定的样本编号到只读结果的映射 | 仅固定合成值。装配时校验并复制，运行时不可替换 |
| MockCall.name、arguments | 预选名称与只读参数，当前仅 document_id 字符串 | 不允许调用方用参数覆盖 task_id、run_id、role、work_id 或权限 |
| call_id | Session 从本地会话标识和本轮序号派生的独立调用编号 | 同一轮最多一次。该编号用于关联审计，模型请求编号另存 |
| MockReceipt.call_id、name、source、data | 匹配调用的编号、固定名称、固定来源 mock 和已验证的结果投影 | 失败时返回分类异常，不能用空 data 表示成功 |
| AuditEntry | session_id、sequence、request_id、call_id、role、允许的业务标识、phase、outcome、error_code、elapsed_ms | 只记录必要元数据。拒绝时使用受控名称或 unknown，避免原样记录恶意输入 |

首版文档查询的输入只有 document_id。固定返回字段为 document_id、title_present 和 title_length，分别为字符串、严格布尔和非负整数。空标题返回 false 与 0，缺少样本则拒绝，不得把不存在的文档当成空标题。结果中不出现文件位置或原始正文。

### 5.3 注册、查询、权限与审计顺序

MockTool 对外只提供声明查询和固定结果查询。前者接收受信任的角色可见范围，返回只读描述。后者由 Session 在通过校验后调用，输入为本次 call_id 与已校验的 document_id，输出为 MockReceipt。调用者不获得底层 fixtures 映射。测试同步点放在调用边界，不作为生产参数，也不构造另一个运行循环。

1. **注册。** 测试装配方一次性构建只读名称映射。检查名称、声明、重复注册和固定结果的类型及样本身份。重复名称直接报错，不采用 ARTEX 按名称覆盖的行为。禁止运行时新增、替换或从字符串加载对象。普通只读映射即可实现，不新增管理类。
2. **查询。** 本地调用方只可查看对当前角色可见的名称、描述和声明。空目录返回空集合，不能因为工具存在就允许调用。首版不把工具描述作为模型可执行能力发布。
3. **判权。** Session 确认来自本地合成测试的显式配置，校验当前角色、允许的名称及关联的文档集合。对 Worker 还必须匹配已发布的 work_id 和它唯一绑定的文档。任何一项缺失、来源不明或身份不匹配均拒绝。调用者没有权限时不披露样本是否存在。
4. **调用。** 开始事件在收到预置调用、进行查询前就登记。通过上述参数、权限和样本范围校验后才进入本步骤。通过后仅对内存映射执行一次匹配。复核结果类型、文档编号、来源和调用编号。数据不符即返回错误，不交给模型。首版无需独立工具执行线程、异步队列或重试。
5. **审计。** 每个已受理的工具调用恰有一个 started 和一个终结事件，终结为 succeeded、denied、failed 或 cancelled。工具成功后模型失败时，工具记录仍为 succeeded，本轮结果另记失败。没有受理的请求不产生虚假工具活动。只在 Session 内存保存受 max_turns 限制的事件快照，不把它称作永久审计。
6. **输出交接。** 只把固定结果的业务字段与明确的 mock 来源作为本轮用户数据交给 Provider。关联编号留在调用方。不得把外部文本拼成高权限指令。默认禁止把含 MockTool 的回合交给真实 Provider。本轮测试装配只接受明确注入的现有 MockLLMProvider，必须在调用前核对，不能仅信任调用者传入的 source 字符串。

**权限边界。** 合成目录许可不赋予任务测试授权。真实运行仍由 [P/pentora/server/engine.py:84-95](../../../server/engine.py#L84-L95) 的准入检查与 [P/pentora/tasks/service.py:51-62](../../../tasks/service.py#L51-L62) 的事务复核保护。资产归属、图锚点、模型输出以及历史回执均不能独立授权。人工 note 入口不能代写工具活动，见 [P/pentora/graphs/exploration/service.py:228-241](../../../graphs/exploration/service.py#L228-L241)。持久审计、权限变化通知与跨进程一致性延期。

## 6. 四类 Agent 的复用建议

### 6.1 创建、注入与释放的责任

**已有。** Server 在应用生命周期同步装配服务，runtime_factory 在任务启动路径构造组件。EngineRuntime 后续在线程内进入自己的 asyncio 循环。当前没有通用的运行级异步 Provider 装配和释放接口。见 [P/pentora/server/app.py:37-62](../../../server/app.py#L37-L62)、[P/pentora/server/engine.py:76-98](../../../server/engine.py#L76-L98)、[P/pentora/engine/runtime.py:55-94](../../../engine/runtime.py#L55-L94)。

**建议分阶段。** 第一阶段独立测试由测试协程创建 MockLLMProvider，借给多个 Session，最后统一等待关闭。第二阶段确需接入 Engine 时，保留同步工厂只传不可变配置与构造方式，在运行循环内建立一份运行级 Provider，再交给三个执行角色。所有角色调用离开后、事件循环退出前，由运行资源所有者等待 Provider 关闭，装配失败也由创建者清理。该接入点需要另行评审，本轮不假定已存在。应用循环内的 Main 入口采用独立 Provider。

| 角色 | Session 实例作用域 | 角色仍负责的事务及返回语义 |
|---|---|---|
| Goals | 本运行首次已获准初始化时创建。已发布引用可直接复用，不重新调用 Provider。完成或失败即释放 | 核对目标内容，使用服务写入，提交后才发布 GoalRef 和目标文本元组。失败不伪造初始化成功。[P/pentora/engine/tests/mocks/documents.py:71-102](../../../engine/tests/mocks/documents.py#L71-L102) |
| Planner | 每次已获准 plan 调用一个短会话。预置等待分支可以直接返回，不为等待保留 Session。wake 后重新按已提交的目标引用构造输入 | 校验事件的运行号和目标，保持 None 表示待通知、空元组表示空批次、非空元组表示已发布工作。目标和批次进度保存在角色业务状态中。[P/pentora/engine/models.py:37-56](../../../engine/models.py#L37-L56)、[P/pentora/engine/tests/mocks/documents.py:104-133](../../../engine/tests/mocks/documents.py#L104-L133) |
| Worker | 每次 check 独占一份 Session。以任务、运行、工作和本次会话共同定位。角色仅共享 Provider、服务和只读工作映射 | 检查工作属于本批次和对应文档。核对输出后经合法事务写回，再返回匹配的 CheckResult。不能把 Token 或工具次数填入 records。[P/pentora/engine/tests/mocks/documents.py:155-184](../../../engine/tests/mocks/documents.py#L155-L184)、[P/pentora/engine/runtime.py:234-260](../../../engine/runtime.py#L234-L260) |
| Main | 每次已受理的用户回合可创建一份 Session。直接读服务即可回答时跳过模型。默认空工具目录 | 按原票据判断任务、分段和回合身份。保留只读查询与等待超时不取消实际查询的语义。服务范围和回合占用由 Main 控制。[P/pentora/engine/tests/mocks/main.py:45-137](../../../engine/tests/mocks/main.py#L45-L137) |

所有角色首版以一次提交为默认值。只有独立的历史验证用例显式开到两次或以上。Planner 和 Worker 不会因会话内部达到上限自行继续调度。Main 的用户分段可以跨回合存在，完整模型历史不会随分段自动恢复。已有 main_sessions 只保存分段元数据。

### 6.2 暂停、取消与业务一致性

- **普通暂停。** 已准入的一次角色调用按现有行为收尾，Engine 关门等待 planning 与 active_work 清空。暂停期间不得借 Session 循环偷偷发起第二批请求。恢复通过 Engine 的现有放行路径进入下一次调用。与 ARTEX 的执行上下文取消策略有差异。见 [P/pentora/engine/runtime.py:133-162](../../../engine/runtime.py#L133-L162)、[P/pentora/engine/runtime.py:195-260](../../../engine/runtime.py#L195-L260)。
- **硬停止或超时。** Engine 结束路径取消工作协程并汇合，取消沿 run_turn 传至 Provider。没有确认退出前 Session 不能报告已清理。应用关闭按停止新工作、清理角色调用、关闭各自 Provider、结束所属循环的顺序进行。见 [P/pentora/engine/runtime.py:55-103](../../../engine/runtime.py#L55-L103)、[P/pentora/llm/provider.py:180-200](../../../llm/provider.py#L180-L200)。
- **独立 Main。** 现有 cancel 只标记正在进行的同步只读操作，wait 使用 shield，线程返回后才释放占用。若将来追加模型请求，应在发起前检查取消，调用中只取消本回合的异步操作，不取消共享 Provider 或任务。现有同步查询仍要等线程实际退出。见 [P/pentora/engine/tests/mocks/main.py:86-135](../../../engine/tests/mocks/main.py#L86-L135)。
- **业务写回。** 在模型等待和合成工具读取结束后才申请 TaskService.run_transaction。由调用者复核运行、授权和文档归属，传同一连接给已有服务。不得跨模型等待持锁。发生提交结果不明或提交后取消时，先依业务标识核实已提交记录，不能依据缺少回执断言已回滚。见 [P/pentora/engine/tests/mocks/documents.py:45-68](../../../engine/tests/mocks/documents.py#L45-L68)、[P/pentora/engine/tests/mocks/documents.py:135-184](../../../engine/tests/mocks/documents.py#L135-L184)。
- **不扩大公共职责。** 目标、节点、锚点、候选记录及其证据由各自业务服务处理，Session 和 MockTool 均无权直接写入。已有入口为 [P/pentora/graphs/exploration/service.py:134-176](../../../graphs/exploration/service.py#L134-L176)、[P/pentora/graphs/asset/service.py:83-101](../../../graphs/asset/service.py#L83-L101)、[P/pentora/findings/service.py:34-48](../../../findings/service.py#L34-L48)、[P/pentora/findings/service.py:150-163](../../../findings/service.py#L150-L163)。

## 7. 一次可确定复现的本地文档核对

以下为**建议测试场景**。输入沿用 [P/pentora/engine/tests/mocks/documents.py:15-26](../../../engine/tests/mocks/documents.py#L15-L26) 的两个样本，目标是验证传递关系。所有预期值提前写入测试夹具，不让一个待测组件生成另一个组件的断言。

| 固定输入 | 工具返回的只读投影 | 预置 MockLLMProvider 回复应表达的内容 |
|---|---|---|
| sample-a，标题为示例甲 | document_id 为 sample-a，title_present 为真，title_length 为 3 | 文档编号为 sample-a，核对结果为有标题 |
| sample-b，标题为空 | document_id 为 sample-b，title_present 为假，title_length 为 0 | 文档编号为 sample-b，核对结果为无标题 |

1. 测试方准备两个已发布的工作引用和固定的请求编号。两个 Session 共享一份 MockLLMProvider，A 仅获准读取 sample-a，B 仅获准读取 sample-b。工具目录可以共享，许可范围按会话隔离。
2. A 的角色提交一份输入并显式指定 document_lookup。Session 记录调用标识、核验授权，读取 sample-a 的预设投影。B 走相同步骤。不存在根据模型文本自动选择下一个工具的环节。
3. 为使完整请求可以精确比对，测试固定数据段的排列。用户输入后换行，追加来源 mock、文档编号、标题存在标志和长度，字段顺序固定，布尔值使用小写字面量。测试应独立准备预期消息。请求 ID 在 CallContext 内传递，业务关联号不拼进正文。现有 MockScript.expected 会比较完整请求，见 [P/pentora/llm/mock.py:12-28](../../../llm/mock.py#L12-L28)、[P/pentora/llm/mock.py:39-59](../../../llm/mock.py#L39-L59)。
4. MockLLMProvider 按请求编号选中各自剧本。测试用 release 事件让 B 先返回，再放行 A。两个结构结果分别通过已声明的严格输出类型。Session 只追加自己的消息对、用量与审计。
5. 角色核对结果编号与本次工作一致，再与独立夹具的预期比对。把 A 的合法回复换成 B 的编号时，结构检查可以通过，但角色必须拒绝写回。将 B 的样本编号作为 A 的工具参数时，必须在模型请求前拒绝。两个用例分别验证业务归属与工具权限，不能相互替代。
6. 两个 Session 关闭后仍能用同一 MockLLMProvider 完成一份新的独立请求。最后由测试所有者统一关闭 Provider，检查无在途登记、无未观察异常。这个测试不写双图，不创建真实发现项，不把合成结果当作安全结论。

## 8. 测试计划与评审门槛

### 8.1 独立组件，建议首版必测

测试在单进程、受控事件循环中运行。只使用明确构造的 MockLLMProvider 和本地映射，不加载任何密钥或真实传输。通过 entered、release、cancel_seen、cleanup_release、exited 控制顺序，测试总超时只用于防挂死。参考 [P/pentora/llm/tests/test_provider.py:42-139](../../../llm/tests/test_provider.py#L42-L139)、[P/pentora/llm/tests/test_provider.py:179-207](../../../llm/tests/test_provider.py#L179-L207)。

| 编号 | 输入或同步步骤 | 必须得到的证据 |
|---|---|---|
| S01 | 为空的初始历史，顺序提交两次，再提交第三次 | 初始消息只出现一次，第二次带完整首轮消息，第三次因上限拒绝。accepted、attempts、completed 各有独立断言 |
| S02 | 首次阻塞在 Provider，向同一 Session 再提交。另建 Session 同时提交 | 第二次立即 busy，不耗轮数。另一会话可获准进入，两份请求和结果完全隔离 |
| S03 | 三个会话共享上限为 2 的 Provider，先阻塞两项，再逆序释放 | 第三项在一个许可真实归还后进入。共享 Session 侧不增加第二层模型排队 |
| S04 | 注册重名、未知名称、空权限、跨角色、跨文档、布尔冒充整数、额外字段 | 非法注册拒绝。非法工具调用不进 Provider，无正文泄露，合法受理后拒绝有完整审计配对 |
| S05 | 无工具、合法工具、缺样本、伪造回执、模型返回形似工具的文本 | 只有明确预置的合法操作产生一次工具成功事件。不存在隐式执行、自动重试和真实网络回退 |
| S06 | 嵌套结构正确、重复键、结构截断、普通文本截断、拒答、模型错误 | 保留 Provider 分类，历史只出现完整成功消息对，失败已知计量不丢失 |
| S07 | 第一轮成功，第二轮失败，第三轮读取历史。另测上下文字节超限 | 第三轮不带残缺输入。超限不发送请求，初始消息和旧快照不被修改 |
| S08 | 等候许可时超时、执行中超时、外部取消后阻塞清理、清理中到达原截止 | 不提前释放占用或许可。实际退出后才完成取消，兄弟请求可继续，区分超时与主动取消 |
| S09 | 关闭与发布先后交换，重复关闭，关闭等待者中途被取消 | 关闭先发生无迟到成功，发布先发生保留已交付结果。无自等待，退出后不可再提交，Provider 仍可供其他会话借用 |
| S10 | 跨事件循环调用、旧编号重用、旧分段和跨运行回执 | 错误循环在入口拒绝。旧结果不进入新历史，不污染新任务计量 |
| S11 | 计量分别为零、缺失、已知失败、无回执取消，以及相同输入缓存回显 | 按字段核对已知小计与缺失次数，工具拒绝不计模型调用，缓存读取不重复累加 |
| S12 | 输入、固定结果和异常中添加合成敏感标记，关闭后检查快照和日志 | 无正文、凭据、原始异常与可修改的嵌套对象。可通过关联号复原各次阶段与结局 |
| S13 | 重复执行样本 A、B，交替清理。在工具成功后注入模型失败 | 每个会话的工具和回合事件各自成对，工具成功不伪造模型成功。关闭实例后无残余任务或未处理异常 |

### 8.2 后续联调，单列验收

| 目标 | 可复用的既有用例与新增检查 |
|---|---|
| 启动及回滚 | [P/pentora/engine/tests/test_mock_v2.py:373-411](../../../engine/tests/test_mock_v2.py#L373-L411)。未提交或授权未通过时，模型与工具实际进入次数都为零 |
| 并发与暂停 | [P/pentora/engine/tests/test_mock_v2.py:33-111](../../../engine/tests/test_mock_v2.py#L33-L111)、[P/pentora/engine/tests/test_integration.py:252-278](../../../engine/tests/test_integration.py#L252-L278)。在 Agent 调用内增加模型同步点，区分工作名额、许可和清理完成时间 |
| 业务事务 | [P/pentora/engine/tests/test_mock_v2.py:114-180](../../../engine/tests/test_mock_v2.py#L114-L180)、[P/pentora/engine/tests/test_business.py:107-177](../../../engine/tests/test_business.py#L107-L177)。使用隔离 PostgreSQL，分别覆盖提交前取消和提交后回执丢失。核对图记录、审计和回执，禁止重复写入 |
| Main 独立取消 | [P/pentora/engine/tests/test_mock_v2.py:182-294](../../../engine/tests/test_mock_v2.py#L182-L294)。局部等待超时仍可再次等待，取消用户回合不停止任务，停止任务不关闭应用 Provider |
| 连续运行与退出 | [P/pentora/engine/tests/test_mock_v2.py:296-341](../../../engine/tests/test_mock_v2.py#L296-L341)、[P/pentora/engine/tests/freeze_probes.py:200-221](../../../engine/tests/freeze_probes.py#L200-L221)。完成 A 再启动 B，旧 Provider 在所属循环关闭，旧票据和结果不能污染 B |

**阶段结论。** 本稿只定义接口、执行顺序与证据要求。建议评审时确认每次提交至多发出一次模型请求，合成工具由调用方显式选定，成功历史与尝试计量分开，Provider 由所属循环的装配方关闭。S01 至 S13 及已有项目回归通过后，才能评估独立组件冻结。后续联调通过前不得宣称真实角色已接入。

**延期。** 不实现真实 Agent 推理、工具调用协议、命令与网络执行、自主规划、持久对话、跨进程恢复、自动压缩、工具并发调度、持久工具审计、Main 任务控制、模型轮换和流式输出。不得将 ARTEX 的可选机制视为本阶段必需依赖。

