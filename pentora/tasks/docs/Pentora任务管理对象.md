# Pentora 任务管理对象与接口

本文对应[任务管理设计 MVP v1.0](任务管理设计.md) 的单进程实现。数据库沿用核心版本 32。一个应用实例管理一个运行名额，暂停时保留名额。部署时只启动一个服务进程，多个进程之间没有共享的内存锁。

## 从一次启动看各对象做什么

1. [任务接口](../../server/tasks.py) 校验参数并调用 [TaskService](../service.py)。服务从 [TaskRepository](../repository.py) 取出带行锁的任务，用[生命周期规则](../lifecycle.py) 检查这次操作是否允许。
2. 服务检查运行名额、目标、模型配置引用和已批准范围。它创建一条运行批次，把时间预算、范围、约束等装入 RuntimeConfig。
3. [TaskManager](../manager.py) 用工厂创建并注册 [TaskRuntime](../runtime.py)。执行器确认启动后才写入运行状态、首次运行时间和截止时间。启动失败时，记录失败批次并清理已分配资源。
4. 后台执行结束时，服务核对任务编号、运行批次编号和实际线程状态。只有当前批次能提交结果。终止或删除时要先确认线程已经停止，释放执行资源。软删除保留探索、活动、资产关联和运行历史。

## 源码索引

| 对象 | 定义 | 职责 |
|---|---|---|
| Task | [models.py](../models.py#L23) | 任务持久化字段及最近一次运行编号，不保存线程 |
| TaskStatus | [models.py](../models.py#L12) | 统一接口和服务层使用的逻辑状态 |
| TaskCreateRequest、TaskEditRequest、StopRequest | [models.py](../models.py#L57) | 创建、编辑、终止请求 |
| ScopeRule、Constraint | [models.py](../models.py#L46) | 创建时提交的结构化范围和文字约束 |
| TaskService | [service.py](../service.py#L20) | 协调命令、事务、授权检查、反馈与恢复 |
| TaskRepository | [repository.py](../repository.py#L40) | 使用应用提供的连接工厂，读写任务、批次和活动 |
| TaskManager | [manager.py](../manager.py#L9) | 通过锁保护唯一运行时，注册、观察、停止和释放 |
| RuntimeConfig | [runtime.py](../runtime.py#L12) | 保存本次运行使用的不可变配置 |
| RunControl | [runtime.py](../runtime.py#L19) | 约定执行器的启动、暂停、恢复、停止、状态和清理行为 |
| MockExecutor | [runtime.py](../runtime.py#L28) | 后台等待模拟结果、停止信号或预算耗尽，使用单调时钟计时 |
| TaskRuntime | [runtime.py](../runtime.py#L96) | 关联任务、探索、批次、运行配置、控制对象和线程句柄 |
| TaskNotFound、Conflict、UnauthorizedScope、InvalidConfiguration、ExecutionError | [lifecycle.py](../lifecycle.py) | 分别对应 HTTP 404、409、403、422、503 |

## HTTP 接口

所有路径均相对于 `/api/tasks`。任务和运行批次编号使用整数。旧的统一控制入口、批量控制和延期接口已移除。

| 方法与路径 | 用法 |
|---|---|
| POST 根路径 | 提交目标，以及可选名称、描述、范围、公司、分类、模型引用、约束、超时秒数和覆盖开关。创建时不运行。 |
| GET 根路径 | 按编号升序返回任务数组。用 after_id 翻页，limit 取 1 到 100，status 按逻辑状态筛选。 |
| GET /{id} | 查看当前状态、最近批次、时间、直接登记的范围和约束。公司批准范围由授权模块在启动时另行读取。 |
| PATCH /{id} | 修改名称或描述。初始探索记录保留创建时的信息。 |
| POST /{id}/start | 仅允许首次启动。没有有效授权范围时返回 403，已有任务占用名额时返回 409。 |
| POST /{id}/pause | 暂停并保留批次，暂停时间不消耗预算。 |
| POST /{id}/resume | 人工请求恢复。普通暂停复用当前批次，中断恢复创建新批次。已暂停的运行若范围或约束发生变化，恢复会被拒绝。 |
| POST /{id}/stop | 请求体必须有非空 reason，作为终止原因。 |
| DELETE /{id} | 运行中或暂停时先停止，随后写入 deleted_at，成功返回 204。 |
| GET /{id}/activity | 按编号升序查看生命周期事件及拒绝原因，支持 after_id 和 limit。 |
| GET /{id}/timeline、GET /{id}/dashboard | 查看活动时间线和任务统计。 |

### 最小验证流程

创建一个目标为“验证时间预算”的任务，将 timeout_seconds 设为 10。scope 中放一项，kind 为 subdomain，value 为 lab.example.org。随后依次调用 start、pause、resume。暂停超过 10 秒也不会在暂停期间超时。恢复后，累计实际运行 10 秒时进入 timeout。若 timeout_seconds 为 0，模拟执行器会一直等待终止或内部结果信号。

授权范围通过现有[范围规则](../../governance/access.py)读取。创建时直接提交的范围按操作人员授权登记。无范围也能建档，但启动和恢复需要至少一条已批准的有效域名、地址或网络范围。文字约束随运行配置保存，模拟器不解释自然语言，也不执行网络请求、模型调用或安全检查。

## 状态和恢复

| API 状态 | tasks.status | agent_runs.state |
|---|---|---|
| created | created | 无批次 |
| running | running | running |
| paused | paused | paused |
| interrupted | paused，结束原因标记为 interrupted | interrupted |
| completed | done | done |
| stopped | done | stopped，若直接终止已经中断的任务则保留原批次的 interrupted |
| failed | failed | failed |
| timeout | timeout | stopped |

应用在[启动和关闭阶段](../../server/app.py)装配与释放运行时。服务重启时，丢失运行环境的任务进入 interrupted，系统不会主动重放。异常退出时无法获知精确的退出时刻，原本运行中的任务按启动恢复时的数据库截止时间估算剩余预算。已经暂停的任务保留原暂停时间。

[验收测试](../test/test_management.py)覆盖事务回滚、并发启动、超时、终止竞争、控制失败、软删除和重启恢复。完成与失败信号由测试直接注入模拟器，不提供对外伪造运行结果的接口。

## 为什么单任务系统需要并发测试

[启动请求互斥测试](../test/test_management.py#L72)向两个任务各发两次启动请求。预期只有一次成功，另外三次返回 409。暂停后仍占用运行名额，名额释放后需要重新发起启动请求。系统不会把被拒绝的请求加入队列。

[结束状态竞争测试](../test/test_management.py#L247)让模拟执行器完成和用户终止请求同时发生。两种结果都可能先到，但同一个运行批次只能成功记录一次最终结果。

在项目根目录运行 `.venv/bin/python -m pytest pentora/tasks/test` 可单独验证任务模块。运行 `.venv/bin/python -m pytest` 会同时收集任务模块和项目公共测试。
