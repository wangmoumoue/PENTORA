# PENTORA Agent 文件索引

从项目入口到 Agent 目录。每个文件后面标注它在源码中的职责。

```text
pentora/
├── __main__.py — python -m pentora 的入口，读取配置并启动 Uvicorn。
├── server.py — 创建 FastAPI 应用，初始化数据库和模型 provider，注册 Agent 路由。
└── agents/
    ├── README.md — Agent 模块的现有说明。
    ├── __init__.py — 声明 agents Python 包。
    ├── routes.py — 定义 Agent HTTP 路由和请求体，将请求交给 AgentService。
    ├── service.py — Agent API 的服务层，读取任务上下文并处理请求。
    ├── main_agent.py — 定义 MainAgent，负责主 Agent 的协调和运行状态。
    ├── context.py — 定义 TaskContext，从数据库读取单个任务的探索与任务上下文。
    ├── contracts.py — 定义规划、工作器和轮次的结果类型，以及策略接口。
    ├── store.py — Agent 的数据库访问层，管理目标、探索记录、事件和运行状态。
    ├── schema.py — Agent 相关的数据库迁移，包含 agent_runs 和 agent_events。
    ├── llm_context.py — 保存当前模型调用关联的任务 ID 和用途。
    ├── llm_utils.py — 从模型返回的文本中提取 JSON。
    ├── engine/
    │   ├── __init__.py — 声明 engine Python 子包。
    │   ├── engine.py — 定义 AgentEngine，管理一轮 Agent 工作的执行。
    │   └── events.py — 定义 AgentEventBus，封装 Agent 事件的发布。
    ├── goals/
    │   ├── __init__.py — 声明 goals Python 子包。
    │   ├── agent.py — 定义 GoalAgent，负责将任务目标拆成子目标。
    │   └── prompts.py — 保存目标拆解使用的模型提示词。
    ├── graph/
    │   ├── __init__.py — 对外导出 AgentGraph 和 AgentGraphState。
    │   ├── graph.py — 定义 AgentGraph，组织 Agent 流程的图结构。
    │   └── state.py — 用 TypedDict 定义 Agent 图共享的状态字段。
    ├── planner/
    │   ├── __init__.py — 声明 planner Python 子包。
    │   ├── planner.py — 定义 Planner，封装规划阶段并接收规划策略。
    │   ├── llm.py — 定义使用语言模型的规划策略。
    │   ├── prompts.py — 将任务上下文渲染成规划阶段的模型输入。
    │   └── rules.py — 定义基于规则的规划策略。
    ├── providers/
    │   ├── __init__.py — 声明 providers Python 子包。
    │   ├── base.py — 定义 LLMProvider 接口和 LLMResponse 返回类型。
    │   ├── deepseek.py — 实现 DeepSeek 模型客户端并按配置构造 provider。
    │   ├── pool.py — 管理 provider 列表并提供统一的模型调用接口。
    │   └── recording.py — 包装 provider，记录调用用途、耗时和错误状态。
    └── worker/
        ├── __init__.py — 声明 worker Python 子包。
        ├── worker.py — 定义 Worker，负责单条工作项的处理和状态更新。
        ├── llm.py — 定义使用语言模型的 Worker 策略。
        ├── prompts.py — 构造 Worker 策略使用的模型提示词。
        └── rules.py — 定义基于规则的 Worker 策略。
```

读 API 入口时，从 `server.py` 跳到 `agents/routes.py`，再跟 `agent_status()` 到 `AgentService.status()`。沿途记下 `task_id` 在哪里被读入，以及 `exploration_id` 从哪里取出。查 Agent 类定义时，直接打开 `main_agent.py`、`goals/agent.py`、`planner/planner.py` 或 `worker/worker.py`。
