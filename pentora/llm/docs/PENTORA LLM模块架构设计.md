# PENTORA LLM 模块架构设计

2026-12-21 · v1.0 修订版 · [ARTEX 源码剖析](ARTEX%20LLM模块源码剖析.md) · [完整调用流程](PENTORA%20LLM完整模型调用流程.md) · [实现与验收](PENTORA%20LLM模块实现与验收报告.md)

**首版提供两种显式选择的实现。** OpenAIProvider 使用官方异步 SDK 调用 Chat Completions，MockLLMProvider 使用本地固定剧本。两者共用单次调用、结构校验、截止时间、并发和关闭逻辑。明确删除旧稿的增量回调与单层字段表。首版没有流式接口，不调用 Responses API。

第 1 节记录项目现状，第 2 至 4 节说明已实现的独立模块，第 5 至 6 节区分原有能力与后续接入建议。测试范围仅覆盖独立调用和原项目回归，未向任何 Agent 注入真实客户端。

## 1. 已有边界与实际接入缺口

| 已有代码 | 可确认的行为 | 对设计的约束 |
|---|---|---|
| [pentora/tasks/models.py:30-65](../../tasks/models.py#L30-L65)、[pentora/tasks/repository.py:55-99](../../tasks/repository.py#L55-L99) | 创建任务可传正整数 llm_profile_id。仓储用 FOR KEY SHARE 核对存在性，写入 tasks | 存在性检查不能证明格式、凭据和能力可用。当前创建链路没有同时建立模型候选链 |
| [pentora/tasks/runtime.py:13-31](../../tasks/runtime.py#L13-L31)、[pentora/tasks/service.py:106-119](../../tasks/service.py#L106-L119)、[pentora/tasks/service.py:226-240](../../tasks/service.py#L226-L240) | 不可变 RuntimeConfig 携带 budget、llm_profile_id、scope、constraints。进入 running 的提交路径复查配置 ID 等 | 同一个 ID 下的模型内容变更不在比较范围内。任务预算由任务层维护 |
| [pentora/server/app.py:37-62](../../server/app.py#L37-L62)、[pentora/server/engine.py:76-98](../../server/engine.py#L76-L98) | 应用生命周期创建公共服务与 Engine。runtime_factory 能拿到运行配置，现有 agent_factory 仅收到任务号、运行号、探索服务和资产服务 | 当前没有 Provider 参数和异步清理钩子，不能声称已经注入模型 |
| [pentora/engine/models.py:9-65](../../engine/models.py#L9-L65)、[pentora/engine/runtime.py:55-94](../../engine/runtime.py#L55-L94) | 每个运行在线程内启动事件循环，运行一个规划循环和 1 至 8 个工作循环，结束取消并等待循环退出 | 共享异步资源要绑定实际运行循环。Worker 数、模型并发数、控制命令超时分别配置 |
| [pentora/engine/runtime.py:112-194](../../engine/runtime.py#L112-L194)、[pentora/engine/runtime.py:195-260](../../engine/runtime.py#L195-L260) | 提交后激活，准入检查后调用目标、规划及共享 Worker。暂停关门并等在途工作退出，任务结束时取消 | Provider 不参与授权、事件通知或任务结算。CheckResult.records 是业务记录数 |
| [pentora/engine/tests/mocks/documents.py:15-68](../../engine/tests/mocks/documents.py#L15-L68)、[pentora/tasks/service.py:51-62](../../tasks/service.py#L51-L62) | 现有文档夹具按运行创建，使用本地样本、独立运行事务和业务服务 | 新夹具可复用输入，禁止在模型等待期间占用任务行锁 |
| [pentora/engine/tests/mocks/main.py:45-73](../../engine/tests/mocks/main.py#L45-L73) | MockMainAgent 归测试应用循环所有，按允许的任务范围只读受理 | Main 不进入 Components，不与运行线程共享 asyncio 对象 |

[Agent 详细架构设计](../../agent/docs/architecture/PENTORA%20Agent%20详细架构设计.md) 第 3 至 6 节将目标、批次、工作和用户回合分开。本设计沿用这个分工。一次模型响应仅回答单次请求，不能直接作为批次完成、目标达成、人工复核或授权扩大依据。

## 2. 调用边界与源码

| 文件 | 责任 |
|---|---|
| [公共入口](../__init__.py) 与 [models.py](../models.py) | 导出运行协议、配置、消息、结果和安全异常。导入时不会创建客户端 |
| [provider.py](../provider.py#L10-L51) | LLMProvider 只要求只读配置、异步 complete 和异步 aclose。两个实现共享内部执行逻辑。内部 _Reply 仅用于适配结果交接 |
| [openai_provider.py](../openai_provider.py#L38-L116) | 唯一的真实协议入口。将统一消息传给官方 AsyncOpenAI，使用 SDK 构造和发送请求、分类传输失败，再用 SDK 的 ChatCompletion 类型严格校验原始响应 |
| [mock.py](../mock.py) | 测试方显式导入。匹配固定请求、返回预设回复或注入错误，无外连 |
| [tests](../tests) | 对共用契约使用异步同步点，对 OpenAI 使用真实 SDK 和 httpx.MockTransport |

调用方持有 Provider，Provider 持有只读配置及事件循环内资源。一次 complete 对应一个受跟踪的子操作，最多提交一次模型请求。调用方负责提供消息和检查结果的业务意义。模型模块不保存对话、不决定任务进度、不操作数据库、不导入 Agent 或 Engine。没有 LLMManager。

## 3. 数据契约

### 3.1 共享配置与实例

| 持有者及字段 | 含义 |
|---|---|
| [ProviderConfig](../models.py#L47-L61).model、profile_id | 模型标识为 1 至 256 个允许字符。可选正整数 ID 只作来源标识，不会自动读取配置表 |
| max_in_flight | 正整数，默认 2。表示此实例同时持有执行许可的操作数。不同实例各有上限 |
| timeout_seconds | 有限正数，默认 30 秒。从进入 complete 开始计算，含等待许可 |
| max_output_tokens | 默认为 2048，作为未指定时的输出上限及调用者可请求的最大值 |
| max_response_bytes | 默认为 1 MiB，检查回复文本的 UTF-8 字节数。非流式 SDK 此时已经读完响应，不能限制传输层峰值内存 |
| OpenAIProvider 的 api_key、base_url | 构造时必须显式传入非空凭据和 HTTPS API 根地址，标准地址为 https://api.openai.com/v1 。拒绝用户信息、查询和片段，不跟随重定向。由受信任装配方指定，禁止直接接受终端用户的地址输入 |
| OpenAIProvider 的 transport、客户端 | 可选传输仅供受控测试注入。实例独占异步 HTTP 客户端和 SDK 客户端，关闭时连同传输释放。不能把同一传输分给不同所有者 |
| 共享状态 | 创建循环、并发许可、在途编号到子操作的登记和唯一关闭操作。配置不存密钥，实际客户端私有持有凭据。禁止把客户端对象或内部字典写入日志 |

配置冻结后可在不同线程传递。Provider 在运行中的事件循环创建，complete、aclose 和异步上下文均在该循环使用。应用与任务线程可以使用相同配置，分别创建客户端。借用者只能结束自己的请求，实例所有者负责统一关闭。

### 3.2 请求、输出与作用域

| 对象和字段 | 含义与约束 |
|---|---|
| [Message](../models.py#L64-L72).role、content | 每条消息有独立角色和非空白文本。支持 system、developer、user、assistant，保留顺序和原文 |
| LLMRequest.messages、max_output_tokens | 输入列表防御性复制成不可变元组。输出上限可省略，指定时为不超过配置上限的正整数 |
| LLMRequest.output | 可空的受信任 Pydantic v2 模型类。省略即文本模式。请求方提供声明，禁止由外部数据动态指定执行代码 |
| [CallContext](../models.py#L91-L100).request_id、deadline | 省略上下文时自动生成唯一编号。显式编号仅使用非敏感标识。截止为所属循环单调时钟的绝对时间，不能传墙钟时间戳 |
| 单次局部状态 | 入场时刻、实际截止、计时器、当前阶段、结构描述、响应和用量。任何一个请求都没有读取其他请求历史或最后一次响应的接口 |
| [LLMResponse](../models.py#L103-L112).request_id、source、model、profile_id | 关联原请求，区分 openai 与 mock。OpenAI 返回供应端实际报告的模型名，可能与请求别名不同 |
| text、parsed、finish_reason、elapsed_ms | 完整文本与可选的结构结果。对象递归转只读映射，数组转元组。stop 表示模型正常结束，length 表示文本被截断。耗时包含等待和校验 |
| [TokenUsage](../models.py#L15-L25).input_tokens、output_tokens、cache_read_tokens、cache_write_tokens | 分别对应 prompt_tokens、completion_tokens、prompt_tokens_details.cached_tokens 及暂无对应字段的缓存写入。无报告为空，显式零为零。读取缓存通常已包含在输入中，不重复相加 |
| LLMError.code、stage、request_id、usage | 稳定错误码、发生位置、可用的关联编号和已取得的计量。配置失败时可以没有编号。外部取消保留原生取消信号 |

### 3.3 结构化返回

调用方可以定义包含嵌套对象、数组和可空值的模型。例如文档清单可包含多条标题及数量，每条记录也有自己的类型约束。根必须是对象，所有对象层级禁止额外字段，所有键必填。需要空值时使用必填的可空类型。由 Pydantic 生成验证用 JSON Schema，通过 response_format 的 json_schema 和 strict 提交。该检查覆盖基本形状，具体模型仍可能不支持部分 Schema 关键字。

返回后先检查 SDK 的响应封装，再对正文拒绝重复键、尾随内容、非有限数字和错误类型，执行严格模型校验，按别名导出 JSON 值并递归冻结。只支持可以进行上述 JSON 投影的受信任模型。不能用模型字段合法性证明记录属于当前业务。调用者仍需核对工作编号和运行归属。未引入会话级历史格式、工具块或多模态协议。

## 4. 方法、异常和生命周期

[complete](../provider.py#L80-L117) 检查所属循环、关闭状态、编号冲突和上限，在让出执行权前登记子操作。[_execute](../provider.py#L118-L179) 取较早截止，等待许可后再准备结构、发出一次请求并校验结果。许可由异步上下文归还，登记由外层最终清理。调用方收到的只有一次最终结果或一次失败。

[aclose](../provider.py#L180-L200) 首次进入就拒绝新工作，关闭请求共享同一清理操作。取消正在执行和等候许可的子操作，等它们真正退出再关闭客户端。关闭等待者自身被取消不会取消底层关闭操作，所有者应再次等待关闭确认。正常使用优先选择异步上下文。异步清理可能超过请求截止，调用方必须预留退出时间。

| 情况 | 结果与责任 |
|---|---|
| 非法配置、输入、结构或剧本 | invalid_config、invalid_request、invalid_schema、invalid_script 或 script_mismatch。不会自动换模型 |
| 所属循环错误、关闭、重复编号 | wrong_loop、closed、duplicate_request。只检查在途重复，不承诺跨时间幂等 |
| 超时或取消 | timeout 区分 admission、request 等阶段。截止和外部取消不会重复打断正在进行的资源清理。主动取消继续抛出 CancelledError |
| 连接或 HTTP 异常 | transport、authentication、permission、rate_limited、timeout 或 upstream。SDK 自动重试数为零，HTTP 客户端不使用环境代理 |
| 响应异常 | protocol、refused、response_too_large、invalid_output。普通文本允许带 length 返回，结构化截断拒绝。已确认用量尽可能随错误传出 |
| 清理失败 | cleanup_failed。实例继续拒绝新请求，再次关闭仍可观察失败 |

MockScript 以 request_id 对应预设的 expected、text、reason、usage 和可选 error。entered 与 release 控制正常执行，cancel_seen 与 cleanup_release 控制延迟清理，exited 确认实际退出。同步事件归测试循环，禁止复用旧运行的事件。Mock 按相同规则检查结构和字节上限，无法匹配就明确失败。

## 5. 与现有运行时的装配建议

### 5.1 分两步接入

**已实现，独立验证。** 测试用例在自己的异步上下文创建并最终关闭 MockLLMProvider。无需调整 create_app、RuntimeConfig、Components、Agent 协议或任务服务。测试显式选择合成配置，允许任务没有 llm_profile_id，不要求插入伪造供应商配置。

**建议，后续跨模块夹具。** 沿用四参数 agent_factory 创建本次运行的三类模拟组件。测试闭包只捕获不可变剧本和初始化参数。当前运行时在工作线程执行 asyncio.run，因此不能在同步工厂内提前创建绑定应用循环的异步客户端。可在本批次首次获准进入 goals 时在运行循环创建共享实例，按运行保存于测试闭包，供后续两个角色使用。该顺序仅适用于现有先 Goals 后 Planner 再 Worker 的批次。

当前 EngineRuntime._serve 会回收角色协程，尚无通用异步 Provider 清理入口。**需要拥有跨调用资源时**，建议在实际联调阶段给运行装配结果增加一个可选的异步清理回调，默认无操作。由运行循环在角色协程全部退出后、事件循环关闭前等待它。实例一创建即登记清理，初始化失败也走相同路径。不能依赖最后一个 Worker 或仅在成功批次里关闭。若不改装配点，独立测试应自行持有并关闭实例，不能把 Engine 级清理宣称为已验证。

| 调用方 | 共享和局部责任 | 返回边界 |
|---|---|---|
| Goals | 借用本运行 Provider，构造目标样本请求，独立请求编号 | 验证合成结果后仍向 Engine 返回原目标元组 |
| Planner | 借用同一实例，仅对已给定文档清单做固定响应核对 | 等待、空批次、有工作批次沿用原契约。通知和工作编号由现有机制负责 |
| Worker | 多个 check 可并发调用同一实例。文档、work_id、缓冲和事务分别属于各次调用 | 通过服务持久化后返回原 CheckResult。Token 数不写入 records |
| Main | 保持只读，未来如需合成答复，由测试应用在自己的循环单独创建和关闭实例，只共享不可变配置 | 会话取消仅影响本回合，不能停止任务。实例许可独立，不占 Engine 名额 |

### 5.2 运行控制和提交窗口

- **启动与暂停。** 构造工厂不发请求。沿用 Engine 提交后放行和授权检查。普通暂停等待已准入的角色调用结束，包含它正在等待的许可。把一次受限请求视作本次角色调用的一部分。暂停不清空剧本、不主动补发。恢复由任务层同步预算。若将来一次角色调用需要连续启动多个请求，应先设计新的准入检查点。
- **预算。** 当前角色接口未直接提供 Engine 的单调截止值。首版依靠任务取消加单次本地超时。未来若装配方可以提供当前有效截止，再传入 CallContext。禁止从初始 RuntimeConfig.budget 在每次请求时重新起算一整段时间，禁止把 EngineConfig.control_timeout 当作模型时限。
- **写入。** 模型响应在事务外获取和校验。角色在短暂的 TaskService.run_transaction 内复核运行归属和授权，交由现有业务服务写入。原有检查不包含模型内容版本。若未来要求配置变更阻断写回，需在同一事务增加来源核对。Provider 本身从不接触连接。
- **迟到与取消。** 提交前取消应中止未提交写入。若数据库已提交、调用方却未收到回执，按原运行和业务标识复查结果，不自动重跑模型或重复写入。取消等待同步数据库线程不能证明事务回滚。旧 run_id 的回执不得写入新运行，旧用户票据不得覆盖新回合。模型层的 request_id 只辅助定位。

## 6. v33 数据适配和计量

表结构来自 [pentora/database.py:9-14](../../database.py#L9-L14) 指向的 pentora/pentora_sql/schema.sql。下表把已存在的字段与建议用途分开。

| 已有表及字段 | 数据库事实 | 首版处理及未来边界 |
|---|---|---|
| llm_profiles.id、name、format、model、base_url、api_key、created_at、updated_at | id 为 bigint 主键，名称唯一。地址和密钥可空。格式限制为 openai、anthropic、openai-responses、ollama、bedrock-gateway。见 [pentora/pentora_sql/schema.sql:437-447](../../pentora_sql/schema.sql#L437-L447)、[pentora/pentora_sql/schema.sql:824-827](../../pentora_sql/schema.sql#L824-L827) | 无 mock 格式，不扩枚举。数据库允许的格式不代表已经有协议实现。api_key 为 text，表结构不能证明加密。禁止把整行注入 Agent |
| tasks.llm_profile_id、active_llm_profile_id、llm_rotate | 两个配置引用可空，删除配置后置空。轮换默认 false。见 [pentora/pentora_sql/schema.sql:648-650](../../pentora_sql/schema.sql#L648-L650)、[pentora/pentora_sql/schema.sql:1202-1202](../../pentora_sql/schema.sql#L1202)、[pentora/pentora_sql/schema.sql:1214-1214](../../pentora_sql/schema.sql#L1214) | 当前 RuntimeConfig 只携带前者。首版不写活动项、不启动轮换 |
| task_llm_profiles.task_id、profile_id、position、status、last_error、exhausted_at、时间戳 | 任务与配置组合主键，任务内位置唯一且非负。状态为 ready 或 quota_exhausted，默认 ready。任一父记录物理删除级联删除关联。见 [pentora/pentora_sql/schema.sql:543-554](../../pentora_sql/schema.sql#L543-L554)、[pentora/pentora_sql/schema.sql:857-860](../../pentora_sql/schema.sql#L857-L860)、[pentora/pentora_sql/schema.sql:1169-1172](../../pentora_sql/schema.sql#L1169-L1172) | 当前任务创建路径不自动填链。软删除不会触发物理级联。Mock 不修改候选状态或 last_error，禁用隐式供应商切换 |
| activity.exploration_id、node_id、worker、kind、metadata、main_seg、is_error 及四项 Token | 四列均为可空 integer。result 有专用覆盖索引。见 [pentora/pentora_sql/schema.sql:65-83](../../pentora_sql/schema.sql#L65-L83)、[pentora/pentora_sql/schema.sql:916-918](../../pentora_sql/schema.sql#L916-L918) | 可作为后续结果摘要落点。索引不提供请求幂等约束，也不说明当前已有计量写入 |

**以后启用配置读取的最小规则。** 由 Server 装配方在已有任务配置之外显式提供单配置读取能力。现有四参数工厂没有运行配置，届时可另设可选装配参数传递只读快照，保留原工厂路径。仅当显式启用配置模式时，要求指定配置存在、协议受支持、必要参数完整。若发现轮换开启、活动项冲突或多候选语义不明确，直接报配置不支持，不猜默认项。单一关联如存在必须匹配且 ready。使用短连接读取，释放后再创建实例。配置更新触发器见 [pentora/pentora_sql/schema.sql:1066-1072](../../pentora_sql/schema.sql#L1066-L1072)。updated_at 可帮助诊断，不能当作链版本锁。首版无热更新或凭据撤销保证，实际接入前必须确定在途调用和配置撤销策略。

### Token 口径

1. **一次调用一份最终值。** Mock 在剧本中明确给出最终用量，不按字符数猜测。流式中间快照若存在只供归并，回显不能再次累加。未来协议适配器先分清累计值和增量值再统一交付。缓存读写独立展示，不把四列直接相加当作计费总量。
2. **缺失和失败。** 已知零保留零，没有报告保留空。部分失败只暴露已知值，不能由失败推断零消耗。取消未能返回计量时保留未知。按请求编号对最终结果去重，分项报告已知小计与缺失请求数。示例中两次输入为 12 和未知时，已知小计为 12，缺失一项，不能声称完整输入总量为 12。
3. **首版只在内存验证。** [pentora/graphs/exploration/service.py:228-241](../../graphs/exploration/service.py#L228-L241) 的 record_activity 固定写 note，不能复用为 Token 计量入口。任务生命周期审计也不承担模型账单。首版不写数据库，不新增表，不给合成数据估算真实费用。
4. **以后确有持久化需求时**，由探索业务服务在受保护事务内追加每次角色调用的一条 result 摘要，四项用量分别映射同名列。只记录必要归属与来源元数据，校验节点归属及整数范围，禁止静默截断。多次请求按上述口径汇总，缺失项用空及缺失计数表达。避免再把 usage 快照加入结果总数。现有表没有请求唯一键，提交不确定时需先核对，不能承诺精确一次计量。只读 Main 不应为此绕过写权限。

## 7. 取舍与验收

保留 ARTEX 的 Provider 与会话分界、共享配置、独立请求上下文及分项计量。简化为单次非流式调用和显式选择实现。流式输出、Responses API、其他供应商、自动轮换、候选池、熔断、热更新、持久计量和真实 Agent 装配均延期。验收证据见[实现与验收报告](PENTORA%20LLM模块实现与验收报告.md)。

## 8. DeepSeek 的 OpenAI 兼容配置

在所属异步循环中显式调用 `OpenAIProvider.from_deepseek(Path(".deepseek.key"))`，示例路径相对于仓库根目录。部署时由装配方传入可信的绝对路径。密钥单独存放，文件权限为 600，不提交 Git。文件不可用时拒绝初始化，不读取环境密钥。用异步上下文管理实例，或在退出时等待 aclose。

沿用 [DeepSeek 官方 OpenAI 兼容入口](https://api-docs.deepseek.com/)，默认模型 deepseek-flash，可通过 config 显式指定其他支持的模型。仅对 api.deepseek.com 使用 [max_tokens 和 json_object](https://api-docs.deepseek.com/api/create-chat-completion/)。结构化请求需要调用方在消息中明确要求 JSON 并说明字段，服务端不接收本模块的严格 Schema，本地仍按声明验证。响应 source 表示 openai 协议。没有自动供应商切换。
