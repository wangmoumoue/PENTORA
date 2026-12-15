# PENTORA MVP 核心功能清单

## 项目目标

参考 ARTEX 的核心架构，使用 Python 实现面向授权实验环境的安全测试与证据审计平台。开发周期为两个月，优先保证核心功能完整、可靠、可测试。

## 1. Task Manager（任务管理）

- 任务创建、查询与生命周期管理。
- TaskRuntime 运行时对象及依赖装配。
- 任务暂停、恢复、取消与状态持久化。

## 2. AssetGraph（资产图）

- 资产节点与关系边管理。
- 资产去重、来源记录及查询。
- 资产与任务关联，使用授权资产清单或实验数据。

## 3. ExplorationGraph（探索图）

- Begin、Goal、Intent、Fact、Finding、Hint 节点。
- 节点关系与 Anchor 双图关联。
- 图数据持久化与查询。

## 4. Agent System（智能体体系）

- Goals Agent：整理用户需求、目标与约束。
- Planner：制定受控检查计划。
- Worker：处理预定义检查及实验数据。
- MainAgent：自然语言交互、状态查询与任务控制。
- 基础会话管理。

## 5. Agent Engine（调度引擎）

- Planner 与 Worker 的基础协作机制。
- 检查任务状态管理、并发控制及事件通知。
- 基础心跳、异常恢复与暂停恢复。
- 在模拟环境中验证调度行为。

## 6. Tool System（工具系统）

- Tool Registry、Tool Schema、统一调用接口。
- 参数校验、授权范围检查、超时及执行审计。
- 默认拒绝未授权操作，限制为预定义只读检查及模拟工具。

## 7. Evidence System（证据系统）

- Activity、Fact、Finding、Evidence 记录及关联。
- 证据来源追溯与发现项验证。
- 无充分证据的发现不得标记为已验证。

## 8. User Interface & Report（交互与报告）

- FastAPI 后端接口。
- 简易 MainAgent 聊天窗口。
- 任务管理、资产及发现项查询界面。
- Markdown / JSON 基础报告生成。
