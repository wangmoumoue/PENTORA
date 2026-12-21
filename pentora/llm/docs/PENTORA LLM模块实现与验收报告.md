# PENTORA LLM 模块实现与验收报告

2026-12-21 · 独立调用阶段 · [架构设计修订版](PENTORA%20LLM模块架构设计.md) · [完整模型调用流程](PENTORA%20LLM完整模型调用流程.md)

**阶段结论**　可冻结独立 LLM 模块的非流式调用接口及已验证的 DeepSeek 兼容配置。普通文本和固定合成文档 JSON 各完成一次真实调用。真实 OpenAI 服务、其他模型及 EngineRuntime、MainAgent 的跨模块联调均未验收。第 3 节记录自动化回归，第 4 节记录独立的真实请求，第 5 节明确后续装配责任。

## 1. 修改范围

| 文件 | 实际修改 |
|---|---|
| [requirements.txt](../../../requirements.txt)、[requirements-dev.txt](../../../requirements-dev.txt) | 固定官方 openai 2.29.0，声明直接使用的 httpx 和 Pydantic v2。httpx 从开发依赖移至运行依赖 |
| [pytest.ini](../../../pytest.ini) | 把 pentora/llm/tests 加入默认收集路径 |
| [__init__.py](../__init__.py)、[models.py](../models.py) | 公共入口及配置、上下文、消息、请求、响应、计量、安全异常和结构校验 |
| [provider.py](../provider.py) | 统一异步入口、在途登记、并发许可、超时、取消确认、异步上下文和关闭 |
| [openai_provider.py](../openai_provider.py) | 官方 AsyncOpenAI 的 Chat Completions 适配。显式 HTTPS 地址和密钥、受控传输、无重试、无重定向、日志保护 |
| [mock.py](../mock.py) | 固定剧本、同步事件及故障注入，显式选择 |
| [tests/__init__.py](../tests/__init__.py)、[test_provider.py](../tests/test_provider.py)、[test_openai.py](../tests/test_openai.py) | 独立测试包、共用契约和 SDK 模拟传输回归 |
| 本目录三份 PENTORA 文档 | 原设计原位修订，新增自然语言流程及本报告。保留 ARTEX 剖析 |

没有改动数据库结构、任务管理、Engine、双图、Server 及现有 Agent 实现。没有增加模型管理器或调度器。

## 2. 对象关系和调用结果

同一个运行循环可以复用一个 Provider。实例持有不可变配置、在途登记和有限许可，OpenAI 实例另外拥有 SDK 客户端。每份请求持有独立消息和结构声明。complete 先登记再等待许可，随后调用指定实现、校验完整响应、汇总单次用量并归还许可。Mock 和 OpenAI 均走这条公共路径。不同循环只能复用配置。

标准 OpenAI 路径以官方 SDK 序列化，使用非流式的 max_completion_tokens 和可选 json_schema。响应使用 SDK 的 ChatCompletion 类型严格校验。结构结果由调用者声明的 Pydantic 模型验证并递归冻结。Token 数保留未知与显式零的区别。调用方拥有结果，模块不记录正文或持久化账单。

## 3. 自动化回归与模拟传输证据

使用项目虚拟环境 Python 3.12.3，安装指定版 SDK，pip check 无依赖冲突。专项测试通过进程内事件和 httpx.MockTransport 驱动。全量回归另启临时 PostgreSQL 集群，仅监听私有 Unix 套接字，通过 PENTORA_TEST_PG_DSN 指向该集群，项目夹具再创建独立随机数据库。测试结束后已停止集群并移除临时目录。

| 最终命令 | 结果 |
|---|---|
| .venv/bin/python -m pytest pentora/llm/tests -q --tb=short | 50 passed，0.71 秒 |
| .venv/bin/python -m pytest -q --tb=short | 256 passed，48.86 秒，包含上述 50 项 |

| 验收点 | 证据及结果 |
|---|---|
| 配置与安全 | [连接参数及错误](../tests/test_openai.py#L31-L102) 验证空密钥、无效 HTTPS 地址、环境冲突、HTTP 307、401、403、408、429、500。记录到的请求使用显式配置，错误只发送一次，测试正文和密钥未进入捕获的 DEBUG 日志 |
| 协议与结构 | [SDK 请求](../tests/test_openai.py#L31-L65) 验证路径、消息顺序、模型、非流式、嵌套结构与不可变结果。[本地校验](../tests/test_provider.py#L140-L173) 验证重复键、缺字段、错误类型、额外字段、截断及限制 |
| 并发隔离 | [三个请求两个许可](../tests/test_provider.py#L58-L84) 用事件证明第三个请求等待，前两个可逆序结束。重复编号拒绝，等候超时不占用额外许可 |
| 取消和回收 | [延迟退出及并发关闭](../tests/test_provider.py#L87-L139) 与 [SDK 在途取消](../tests/test_openai.py#L128-L153) 验证取消确认、等候者清理、其他请求继续、跨循环拒绝、后续复用 |
| 失败和计量 | [模拟传输异常](../tests/test_openai.py#L106-L124) 与 [数值及关闭异常](../tests/test_openai.py#L158-L198) 验证拒答、网络异常、非法计数、缺失与零、清理失败以及再次关闭 |

### 实现期间独立复现并修复的缺陷

1. **关闭过程中截止时间二次取消。** 首轮全量 246 项通过后新增 [test_shutdown_cleanup_survives_deadline](../tests/test_provider.py#L179-L197)。先阻塞请求，调用关闭，等待收到取消，再让截止时间经过。原先的超时上下文再次取消了清理协程，测试观察到未放行清理却已退出。改为在 [执行操作](../provider.py#L118-L178) 上登记单调计时器，仅在尚未取消时发出取消，并在最终路径撤销定时器。原断言通过。
2. **SDK 宽松解析掩盖非法计数。** [test_invalid_token_count](../tests/test_openai.py#L158-L166) 中完整协议响应携带布尔值或数字字符串时，原解析路径把它们转换成合法整数，产生两项失败。改由 [OpenAI 适配器](../openai_provider.py#L73-L110) 获取 SDK 原始响应并交给其 ChatCompletion 类型严格验证。布尔值、数字字符串、小数和负数四项均拒绝，未放宽断言。

### DeepSeek 分支覆盖

[架构设计第 8 节](PENTORA%20LLM模块架构设计.md)与 [from_deepseek 和请求适配](../openai_provider.py#L43-L110)一致。显式读取指定文件，地址固定为 https://api.deepseek.com，默认模型 deepseek-flash，允许显式配置覆盖。仅按该主机名调整参数。source 表示协议，仍为 openai。普通 OpenAI 分支继续使用原有参数。

- [已有用例](../tests/test_openai.py#L202-L223) 使用假密钥和模拟传输，验证缺失文件拒绝、默认模型、请求地址、max_tokens、文本回复及不符合类型的 JSON 被拒绝。
- [本轮新增用例](../tests/test_openai.py#L227) 使用模拟传输补齐正常嵌套 JSON、显式模型与请求上限、分项用量、HTTP 429 不重试、日志脱敏和客户端关闭。原测试不变。
- [pytest.ini](../../../pytest.ini) 的默认收集路径包含模块目录。实际执行 collect-only 确认上述两个测试均在全量集合中。自动化测试无须真实密钥，不会发起模型外连。真实请求不计入 pytest 数量。

## 4. 真实 DeepSeek 调用

在独立事件循环中使用同一份默认配置和同一个真实客户端，依次发送两次非流式 POST 请求。通过 HTTP 客户端事件钩子核验目标为 api.deepseek.com 的 /chat/completions、模型为 deepseek-flash、stream 为 false、max_tokens 为 2048。两次各发出一次请求，无重试、无模拟传输。仅记录白名单参数、状态和比对结果。

| 场景 | 请求差异及结果断言 | HTTP 与结束原因 | 输入 Token | 输出 Token | 缓存读 / 写 | 客户端耗时 |
|---|---|---|---:|---:|---|---:|
| 普通文本 | 不带 response_format，去掉首尾空白后精确匹配预设的单词 | 200，stop | 41 | 11 | 0 / 未报告 | 2846 ms |
| 固定合成文档 | response_format 为 json_object。文档 sample-a 含标题和三个条目，document_id、has_title、item_count 分别按字符串、布尔、整数严格校验，再与预期逐项比对，全部一致 | 200，stop | 100 | 93 | 0 / 未报告 | 1255 ms |

两次合计输入 141、输出 104 Token。缓存读取数未重复计入，缓存写入缺失不能推断为零。耗时包含本地处理，不用于推断服务性能或费用。DeepSeek 收到的是 JSON 对象模式和明确的字段说明，严格结构校验在本地完成。这里只验证该样本，不保证任意模型均能满足任意 Schema。

**退出与异常**　退出异步上下文后实际检查 SDK 客户端已关闭，在途登记数为 0。两次真实调用均成功，没有人为触发远端鉴权、限流或超时。相关错误映射、取消和清理异常由第 3 节离线用例覆盖。

**凭据保护**　仅由本地文件显式加载。文件权限 600，git check-ignore 命中仓库根目录忽略规则，Git 索引无该文件。真实测试禁用诊断日志，报告不保存凭据、请求头、请求及响应正文。未把真实调用添加到自动运行的测试中。

## 5. 后续跨模块联调与所有权

| 创建和注入位置 | 共享、取消和关闭约定 |
|---|---|
| [Server 装配](../../server/engine.py#L76-L98) | 同步工厂只准备配置和创建方式。不得在应用循环预建异步客户端再转交给运行线程。Provider 不自行查库、识别角色或控制任务 |
| [EngineRuntime 的运行循环](../../engine/runtime.py#L55-L94) | 未来在每个运行的实际事件循环中创建一份 Provider，注入 Goals、Planner 和共享 Worker。各调用独立传入请求和上下文。暂停保留实例，关闭前先禁止新任务并等待角色协程退出，再在同一循环等待 aclose，最后退出循环。部分装配失败也由创建方清理。下一次运行重新创建 |
| [MainAgent 的现有模拟边界](../../engine/tests/mocks/main.py#L45-L115) | 未来由应用在会话循环单独创建并注入，允许同循环内回合借用。取消单个回合只取消其请求。应用关闭时先停止受理，等待回合清理，再关闭客户端。不能复用或关闭运行线程的客户端 |

以上属于后续设计。两个循环可以复用不可变配置，不能共享异步客户端、许可或在途状态。真实任务启动、暂停、恢复、停止与模型调用的联合验证仍待装配后开展。本轮只补充测试和验收记录，未改运行时架构。

## 6. 冻结范围与未验收事项

- 真实使用要求显式提供受信任的 HTTPS API 根地址、有效密钥和支持 Chat Completions 的模型标识。已验证当前凭据对 DeepSeek 默认模型的两次调用。未验证其他模型权限、实际账单、长期可用性及并发容量。
- 适配器不从环境选择 OpenAI 密钥、租户、项目、服务地址或代理。SDK 自身在导入时仍可能读取其他全局环境设置，例如 Azure 相关变量和日志级别。未使用 Azure 通道。日志测试只覆盖当前依赖版本与模块路径，不能替代部署端日志审查。
- 结构模式要求受信任的严格 Pydantic 对象类型。供应端对 JSON Schema 子集的支持取决于具体模型。非流式字节限制在 SDK 接收响应后生效。合作式取消可能等待清理，无法证明远端已停止计费。
- 本阶段只验收独立客户端所有权。EngineRuntime 装配、Main 会话接入、运行授权、业务写回事务和持久计量没有新增实现。原有项目回归通过不代表这些联调已经完成。
- 延期流式、多供应商、自动轮换、候选池、熔断、配置热更新、会话及工具系统。下一阶段可以依赖当前调用接口，真实运行前仍需在各自事件循环明确创建和关闭责任。
