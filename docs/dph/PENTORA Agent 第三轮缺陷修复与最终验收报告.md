# PENTORA Agent 第三轮缺陷修复与最终验收报告

2026-12-24 · 本地工作树 · 隔离临时 PostgreSQL · 本地合成材料 + MockLLMProvider + 只读 MockTool

## 1. 基线

- 代码基线：当前工作树，未创建新提交、未执行会覆盖工作区的 Git 操作。
- 第三轮进入前全量测试：321 passed。
- 保留 H2、H3、H4、H6 已确认修复；保留 321 项原有用例。

## 2. 实际修改清单

- `pentora/agent/agents/planner.py`：最终交付验收改为只使用最终 `result_refs`，不再使用全部历史 `snap["results"]`。
- `pentora/agent/materials/ledger.py`：
  - 读取结果时拒绝同一工作/同一事实重复结果活动；
  - 检查不同工作间 `call_id` 复用；
  - `_verify_receipt` 要求非汇总工作具有完整观察，区分空观察与缺失；
  - 保留 checksum、归属、观察值摘要与图边校验。
- `pentora/tasks/service.py`：时间线 `timeline` 对 material/document 活动脱敏。
- `pentora/agent/tests/test_agent_workflow.py`：新增真实最终交付遗漏测试（两个不同目标，历史有缺失结果，最终引用故意省略）。
- `pentora/agent/tests/test_agent_lifecycle.py`：新增重复结果活动、必要观察缺失、时间线脱敏断言。
- `pentora/agent/tests/test_material_contracts.py`：严格类型校验（上一轮已留）。

## 3. 缺陷表

| 编号 | 原始故障是否复现 | 根本原因 | 修改位置 | 修改方案 | 实际复验结果 | 剩余限制 | 结论 |
|---|---|---|---|---|---|---|---|
| H1 | 是 | finish 使用全部历史结果计算 accepted，未限制到最终 result_refs | agents/planner.py | accepted 仅来自 result_refs 对应结果 | `test_final_delivery_missing_rejects_after_history_has_result`：两个不同合法目标、结果已持久化、最终省略 missing 结果，任务 failed 且 execution.error=rule_error | 自由文本要求的自动验收仍需人工明确 declared required_results | 已修复 |
| H5 | 是 | 同一工作重复结果活动覆盖字典；空观察不触发完整观察校验；跨工作 call_id 未检查 | materials/ledger.py | 重复 work/fact 报 duplicate_result；全局 call_id 归属检查；非汇总工作必须完整观察 | `test_duplicate_result_activity_is_rejected`、`test_missing_observations_are_rejected` 通过；既有 checksum/边负例保持 | 跨任务引用、布尔/整数混淆、提交未知等更多故障注入尚未全矩阵 | 部分修复（重点已覆盖） |
| M5 | 是 | 任务 timeline 直接返回 activity.metadata | tasks/service.py | material/document 活动去掉 metadata/detail；非材料活动保持兼容 | `test_activity_endpoint_redacts_sensitive_fields` 同时检查 exploration/activity 与 timeline，确认原始材料标记不出现 | 普通运行日志字段白名单未全量审计 | 已修复（HTTP 重点入口） |
| M1 | 上一轮已修 | 来源名称校验 | server/engine.py | 仅允许 mock/openai | 既有 source 组合测试通过 | 实际请求来源与声明来源的一致性未覆盖所有角色 | 保留 |
| M3 | 上一轮部分修 | 字符串/嵌套结构类型 | materials/contracts.py | 严格拒绝字符串/字典/布尔；tuple 不可变 | 既有严格类型测试通过 | required_results 外层 tuple 内部仍为 dict，深冻结未完成 | 部分修复 |
| M4 | 上一轮部分修 | Worker 人工复核用 Conflict | agents/worker.py | 本轮未改；复核语义仍未完全统一 | 未新增专项 | Worker review 仍可能映射为 conflict | 延期 |
| M7 | 上一轮部分修 | 并发计数测试代表性 | tests | 本轮未改 | 未新增确定性事件 | 当前并发数/峰值未完全分离 | 延期 |

## 4. 数据库与事务一致性验证

- H1 负例在真实工作流中先完成 Goals、Planner、Worker，确认存在 `material_result` 持久化记录后，最终 finish 才被 `rule_error` 拒绝，未产生完成审计。
- H5 重复结果与空观察测试在独立临时数据库中直接修改活动记录后调用 `read_result`，均在读取阶段被拒绝。
- 原 checksum 篡改测试、缺失 yields 边测试、跨运行引用拒绝保持通过。

## 5. HTTP 数据保护验证

- 真实 FastAPI TestClient 对同一完成任务的：
  - `/api/tasks/{tid}/exploration/activity`
  - `/api/tasks/{id}/timeline`
  均确认 material/document 活动不再返回 `metadata`/`detail`，原始材料唯一标记（如 `Analytic Geometry`、`B1`）不出现在普通响应。
- 非材料 finding/status 活动元数据保持原样，避免破坏其它模块。
- 内部 ledger 仍使用原始活动 metadata 做完整性核验，未删除历史记录。

## 6. 错误分类与资源释放

- H2 剩余错误、H3 Session 原始 transport 错误、H4 独立取消、H6 旧 document 受管保护回归均保持。
- 本轮未增加 Worker 自动重试，保持保守终止与原始错误保留。

## 7. 测试结果

- 全量 pytest：**324 passed in 62.58s**（隔离临时 PostgreSQL，显式 `PENTORA_TEST_PG_DSN`，`PYTHONDONTWRITEBYTECODE=1`）。
- 原有 321 项全部保留；新增 3 项：`test_final_delivery_missing_rejects_after_history_has_result`、`test_duplicate_result_activity_is_rejected`、`test_missing_observations_are_rejected`。
- 既有 `test_activity_endpoint_redacts_sensitive_fields` 扩展检查 timeline。
- `git diff --check` 干净；旧版 Agent 符号残留 0 命中。

## 8. 已修复 / 部分修复 / 未修复 / 延期

- 已修复：H1（最终交付集合）、M5（HTTP 关键入口）。
- 部分修复：H5（重复结果、观察缺失、调用归属已加校验；更多故障矩阵延期）、M3（深冻结延期）。
- 保留：H2、H3、H4、H6、M1。
- 延期：M4 Worker 人工复核语义统一、M7 确定性并发统计、H5 剩余故障注入矩阵、真实模型能力验收、真实安全工具能力。

## 9. 冻结条件判断

本地合成材料阶段的核心阻断项：
- 最终交付遗漏仍错误完成：已修复并有真实路径负例。
- 重复结果静默接受：已修复并有负例。
- 必要观察缺失识别：已修复并有负例。
- HTTP 时间线泄露原始材料：已修复并有联合 HTTP 验证。
- checksum/图边/取消/旧记录保护：保持通过。

结论：**满足本地合成材料处理阶段的核心冻结条件（H1/H5 重点/M5 重点）**，但 H5 更多故障矩阵、M3 深冻结、M4/M7 等仍为已知剩余项，不能把这些未验证能力标记为已验收。
