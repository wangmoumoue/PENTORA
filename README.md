# PENTORA

PENTORA 是基于 Python 的自主化渗透测试 Agent 系统，也是 ARTEX 的 Python 实现。项目以 ARTEX 源码为行为和数据模型基准，当前实现覆盖本地文档《执行顺序》和《项目定位》第一至第十阶段：任务与环境配置、Asset Graph、Exploration Graph、信息收集与统一工具、执行安全控制、Agent Engine、Goals/Planner/Worker/Main Agent、安全检测与受控验证、Agent 协作增强和结果交付，以及 Web 操作界面与本地部署。任务授权范围既保留文本说明，也以结构化范围规则保存；`running` 表示任务已标记为启动。

## ARTEX 参考源码

- 上游仓库：<https://github.com/BaaRai/ARTEX>
- 本地对照源码（WSL）：`/tmp/artex-ref`
- 本地对照源码（Windows 访问）：`\\wsl.localhost\Ubuntu-24.04\tmp\artex-ref`
- 基线提交：`16d3a3f59d3912e49e3f1a08498ea0c6895d5e03`

该目录仅用于开发期对照，不复制进仓库，也不作为运行时依赖。

## 启动

使用 Python 3.10+、Docker Desktop（或 Docker Engine）和 Docker Compose。从项目根目录操作。

首次配置时，将 `.env.example` 复制为 `.env`，将 `config.example.json` 复制为 `config.json`。在两个文件中填入同一个开发数据库密码。DSN 中的特殊字符需要进行 URL 编码。已有本地配置可以直接使用。

```bash
docker compose up -d --wait
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m pentora
```

如果 WSL 中的 `docker` 无权访问 Docker socket，并且 Docker Desktop 已启动，可以从同一目录调用 Windows 客户端。

```bash
docker.exe compose --env-file "$(wslpath -w "$PWD/.env")" -f "$(wslpath -w "$PWD/compose.yaml")" up -d --wait
```

Compose 使用 PostgreSQL 16，数据库端口绑定到 `127.0.0.1:5432`，数据保存在 `pentora_postgres_data` 卷中。FastAPI 启动时使用项目内固定的 ARTEX 基础 SQL 和 29 个编号迁移初始化空库，共创建 74 张表（含迁移账本）。旧版 PENTORA 迁移账本不再受支持。默认读取当前目录的 `config.json`，`PENTORA_CONFIG` 可指定其他文件。`PENTORA_PG_DSN`、`PENTORA_PORT`、`PENTORA_LOG_LEVEL`、`PENTORA_LOG_FORMAT` 分别覆盖文件中的设置。`PENTORA_LOG_FORMAT=json` 时应用日志以单行 JSON 输出。

默认监听 `127.0.0.1:8787`。打开 [Swagger UI](http://127.0.0.1:8787/docs) 可创建任务并尝试生命周期操作。

## 任务 API

| 请求 | 行为 |
| --- | --- |
| `GET /health` | 检查服务是否已启动 |
| `POST /api/tasks` | 登记任务。必填 `goal`、`scope`，可选 `name`、`description`、环境、分类、公司、超时、覆盖率和目标审批选项 |
| `GET /api/tasks` | 查看任务列表 |
| `GET`、`PATCH`、`DELETE /api/tasks/{id}` | 查看、修改或删除任务；删除同时清理探索记录 |
| `POST /api/tasks/{id}/control` | 提交 JSON，例如 `{"action":"start"}` |
| `GET /api/tasks/{id}/activity` | 查看任务状态变更记录 |
| `GET`、`PUT /api/tasks/{id}/environment` | 查看或替换任务环境标识和配置 |
| `GET /api/tasks/{id}/context` | 一次查看任务、环境、范围、约束、探索和资产统计 |
| `GET`、`POST /api/task-categories` | 查看或创建任务分类 |
| `PUT`、`DELETE /api/task-categories/{id}` | 修改或删除任务分类 |

创建后状态为 `created`。`start` 将任务转为 `running`，`pause` 将运行中的任务转为 `paused`，`resume` 将暂停任务恢复为 `running`。`stop` 可从以上三种状态进入终态 `stopped`；数据库也允许 ARTEX 的 `done`、`failed`、`timeout`。不允许的状态转换返回 HTTP 409，未知任务返回 HTTP 404。

列表和活动接口支持 `after_id` 和 `limit`，按 ID 升序返回。用当前页最后一条的 ID 读取下一页。任务状态和活动记录在同一数据库事务中提交，服务重启后可继续查询。应用日志记录任务 ID、动作和结果状态。

## ARTEX 源码对照

| 源码 | 第一阶段实现 |
| --- | --- |
| [config/config.go](https://github.com/BaaRai/ARTEX/blob/3cb06383fd99ffe7686abe1d375de11da7cfad54/config/config.go) | 从 JSON 加载设置，环境变量优先提供 PostgreSQL DSN。 |
| [db/db.go](https://github.com/BaaRai/ARTEX/blob/3cb06383fd99ffe7686abe1d375de11da7cfad54/db/db.go) | 启动时初始化 PostgreSQL，用 advisory lock 串行化迁移。 |
| [db/tasks.go](https://github.com/BaaRai/ARTEX/blob/3cb06383fd99ffe7686abe1d375de11da7cfad54/db/tasks.go) 和 [db/exploration.go](https://github.com/BaaRai/ARTEX/blob/3cb06383fd99ffe7686abe1d375de11da7cfad54/db/exploration.go) | 沿用任务持久化和追加活动的设计，本阶段将生命周期活动直接关联任务。 |
| [server/server.go](https://github.com/BaaRai/ARTEX/blob/3cb06383fd99ffe7686abe1d375de11da7cfad54/server/server.go) 和 [server/task_control.go](https://github.com/BaaRai/ARTEX/blob/3cb06383fd99ffe7686abe1d375de11da7cfad54/server/task_control.go) | 沿用任务 API 与集中控制入口的组织方式，在 ARTEX 的暂停和恢复操作基础上增加本阶段所需的显式启动和停止。 |

## 双图目录

- `pentora/graphs/asset/` 管理资产、公司、关系、范围和任务资产关联，包含迁移 2–6 的定义。
- `pentora/graphs/exploration/` 管理人工探索节点、关系、资产锚点、覆盖、活动和会话，包含迁移 7–9 的定义。
- `pentora/graphs/common.py` 提供两个图 API 共用的请求字段定义。

`pentora/database.py` 统一注册和执行迁移，`pentora/server.py` 注册两个图的 API。

## 第二阶段 API

启动时自动执行数据库迁移 2，创建以下六张表，并保留迁移 1 中的任务和活动记录。

| 表 | 用途 |
| --- | --- |
| `companies` | 公司目录，按规范化名称去重。 |
| `assets` | 全局资产，支持根域名、子域名、IP、应用、服务和端点。有完整结构化标识时按 ARTEX 的分类规则去重。 |
| `asset_relations` | 带关系类型的有向资产边。 |
| `company_scope`、`task_scope` | 分别记录公司的范围与单次任务的范围，支持域名、IP 和 CIDR。 |
| `task_asset_links` | 关联任务与全局资产，记录人工关联说明。 |

在 Swagger UI 的 **Asset Graph** 中可调用以下接口。表中的路径均以 `/api` 为前缀。

| 方法和路径 | 用途 |
| --- | --- |
| `GET /assets` | 分页查询资产，可按 `type` 和 `company_id` 筛选。 |
| `POST /assets` | 登记资产，输入 `type`、`identifier`，可选 `company_id` 和 `description`。命中已有身份时返回现有记录。 |
| `GET /assets/{asset_id}`、`PUT /assets/{asset_id}` | 查询和更新资产。身份冲突返回 409。 |
| `GET /assets/counts` | 按资产类型统计。可传 `task_id` 统计任务关联的资产。 |
| `DELETE /assets`、`DELETE /assets/{asset_id}` | 批量或单条删除，移除相关关系和任务关联。批量请求体为 `{"ids":[1,2]}`，返回实际删除数量。 |
| `GET /assets/{asset_id}/relations`、`POST /assets/{asset_id}/relations` | 查询进入或离开该资产的关系，或用 `target_asset_id`、`relation` 登记离开该资产的关系。 |
| `PUT`、`DELETE /assets/{asset_id}/relations/{relation_id}` | 从关系的源资产修改目标或关系类型，或删除该边。 |
| `GET /companies`、`POST /companies`、`GET /companies/{company_id}` | 查询及按名称登记公司。用资产 API 的 `company_id` 设置归属。 |
| `PUT`、`DELETE /companies/{company_id}` | 修改公司名称和标志，或删除公司及其范围。删除默认保留资产并清空公司归属，显式传 `?delete_assets=true` 会一并删除所属资产。 |
| `GET`、`POST /companies/{company_id}/scope` 或 `/tasks/{task_id}/scope` | 查询或登记范围，输入 `kind`、`value`，可选 `reason`。相同条目重复登记会更新说明。 |
| `PUT`、`DELETE /companies/{company_id}/scope/{scope_id}` 或 `/tasks/{task_id}/scope/{scope_id}` | 修改或删除指定范围条目。修改为重复规则时返回 409。 |
| `GET /tasks/{task_id}/assets` | 查询任务关联资产。 |
| `PUT`、`DELETE /tasks/{task_id}/assets/{asset_id}` | 关联或解除资产。关联时必填 `source_summary`。 |

列表使用 `after_id` 与 `limit`。任务关联资产列表使用最后一条资产的 ID。域名会转换为小写 ASCII，IP 和 CIDR 会转为标准写法。应用、服务和端点使用调用方提供的标识符。对于需要区分请求方法的端点，调用方可以使用包含方法的稳定标识符。结构化任务范围、第一阶段的任务描述字段 `scope` 和任务资产清单各自保留。公司范围及资产归属均由人工登记。

设计参照 ARTEX 的资产类型、公司归属、范围及任务资产来源模型。PENTORA 采用统一资产身份和显式关系边，直接通过关联表存储任务资产。[ARTEX 表定义](https://github.com/BaaRai/ARTEX/blob/3cb06383fd99ffe7686abe1d375de11da7cfad54/db/schema.sql) · [资产写入](https://github.com/BaaRai/ARTEX/blob/3cb06383fd99ffe7686abe1d375de11da7cfad54/db/assets.go) · [公司范围](https://github.com/BaaRai/ARTEX/blob/3cb06383fd99ffe7686abe1d375de11da7cfad54/db/company_scope.go) · [任务资产](https://github.com/BaaRai/ARTEX/blob/3cb06383fd99ffe7686abe1d375de11da7cfad54/db/task_assets.go)

### 资产详情字段

迁移 3 为 `assets` 增加结构化详情。旧记录保留原有 ID 和关联，域名和 IP 会从既有标识符回填。应用、服务和端点的详情可通过 `PUT /api/assets/{asset_id}` 补录。

| 类别 | 字段 |
| --- | --- |
| 域名及 DNS | `domain`、`root_domain`、`record_type`、`record_value`、`icp` |
| IP 及网络 | `ip`、`c_segment`、`port`、`bound_domains` |
| 应用 | `bundle_id`、`app_name`、`category`、`app_description`、`app_icp` |
| 服务及端点 | `url`、`service_type`、`service_name`、`method`、`status_code`、`content_length`、`page_title`、`technologies` |
| 时间 | `last_seen` |

详情字段可选。`PUT` 在资产类型不变时保留未提交的详情，传入 `null` 可清空非身份详情。更改资产类型时会清空旧类型未提交的详情。资产身份规则见下文。

### 对齐 ARTEX 的资产表

迁移 4 将 `assets` 对齐到 ARTEX 的 35 列，并补入 `company_source`、`task_ids`、`open_ports`、`favicon_mmh3`、`auth`、`params` 和 `extra`。应用仍通过 `identifier` 和 `description` 读写兼容字段，这两列存放在 `asset_api_fields`，并由 `asset_api_records` 视图合并查询。

迁移 4 回填既有关联。迁移 6 起，以 `assets.task_ids` 为写入入口，由触发器同步 `task_asset_links`。手工登记的公司归属使用 `company_source = explicit`。资产接口接受 `open_ports`、`auth`、`params` 等 JSON 对象数组和 `extra` 对象。非空字段 `last_seen` 省略时在新增记录上使用数据库默认值，更新记录时保留原值。

### 目录、范围与平台表

迁移 5 参照同一版本 ARTEX 的表定义，对齐公司、公司范围、任务范围和任务资产关联的列名与类型，新增 `settings`、`task_categories`、`server_logs`，并在 `tasks` 增加公司和分类外键。迁移定义见 `pentora/graphs/asset/catalog_schema.py`。

现有结构化范围记录会迁入 `domain` 或 `net`，API 继续返回旧客户端使用的 `value`。兼容设计保留 `ip` 与同地址的单主机 CIDR 两条记录。任务资产关联的 `source_node_id` 当前允许为空，留作来源标识。本地服务日志仍由 Python logging 写入终端。

### 资产约束与索引

迁移 6 采用 ARTEX 的八条分类唯一索引和十二条查询索引。子域名可按 DNS 记录类型区分，端点按 URL 和 HTTP 方法去重，应用和服务使用各自的结构化身份。POST 命中身份索引时返回现有记录，PUT 修改为已存在的身份时返回 409。仅对未填写完整身份的旧应用、服务和端点，兼容表继续使用 `(type, identifier)` 去重。

资产更新触发器维护 `updated_at`。修改 `assets.task_ids` 会同步任务资产关联表，任务关联 API 会为人工登记保留来源说明。

## 第三阶段 API

迁移 7 建立人工评估探索图。已有任务会自动获得探索记录，新任务在创建时同步生成探索记录。七张表的定义见 `pentora/graphs/exploration/schema.py`。

| 表 | 用途 |
| --- | --- |
| `explorations` | 单次任务的探索记录和状态，一任务一条。 |
| `exploration_nodes` | 人工记录目标、事实、发现和提示，按节点类型约束状态。 |
| `exploration_edges` | 节点间的来源、证明和覆盖关系，约束两端属于同一探索。 |
| `exploration_anchors` | 节点与全局资产的关联。 |
| `task_constraints` | 人工登记允许或禁止的范围说明。 |
| `activity` | 人工备注以及节点、探索状态变更的审计记录。删除节点后保留历史记录。 |
| `main_sessions` | 人工评估会话编号，按探索单独递增。 |

在 Swagger UI 的 **Exploration Graph** 分组中，以下路径以 `/api/tasks/{task_id}/exploration` 开头。

| 方法和路径 | 用途 |
| --- | --- |
| `GET /`、`PUT /status` | 查询探索记录、设置状态。请求的 `status` 为 `open`、`achieved` 或 `failed`。 |
| `GET /nodes`、`POST /nodes` | 查询、创建节点。请求包括 `kind`、`state`、`summary` 和可选的 `detail`。 |
| `GET`、`PUT`、`DELETE /nodes/{node_id}` | 查看、替换或删除单个节点。 |
| `GET`、`PUT /edges` | 分页查询或创建节点关系。写入需提供 `src_id`、`dst_id`、`rel`。 |
| `DELETE /edges/{src_id}/{rel}/{dst_id}` | 删除节点关系。 |
| `GET /nodes/{node_id}/anchors` | 查询节点关联的资产。 |
| `PUT`、`DELETE /nodes/{node_id}/anchors/{asset_id}` | 添加或移除锚点。添加请发送 JSON 请求，例如 `{}`。 |
| `GET /coverage` | 列出任务关联或被探索节点锚定的资产。存在锚点时返回 `covered: true`。 |
| `GET`、`POST /constraints`、`PUT`、`DELETE /constraints/{constraint_id}` | 管理 `allow` 或 `deny` 说明。 |
| `GET`、`POST /activity` | 查询活动或新增人工备注，备注可附在节点上。 |
| `GET`、`POST /sessions` | 查询和创建人工会话编号。创建请发送 JSON 请求，例如 `{}`。 |

结构参照 [ARTEX schema.sql](https://github.com/BaaRai/ARTEX/blob/3cb06383fd99ffe7686abe1d375de11da7cfad54/db/schema.sql)，PENTORA 的探索关系、活动、会话用于人工评估记录。范围说明作为记录存储，`covered` 表示有节点锚点。

迁移 8 补充探索节点的人工记录字段 `priority`、`owner`、`blocked_reason`、`delete_reason` 和 `content_version`。创建或编辑节点可填写前四项，编辑成功后版本号递增。活动表包含错误标记、会话分段和操作审计字段；人工活动 API 接受可选的 `is_error`。

### 双图引用完整性

迁移 10 校验任务资产关联的来源节点必须属于同一任务，并阻止直接修改探索与节点的父级。删除节点会清空关联的来源节点 ID，保留任务资产关联。写入资产的 `task_ids` 时会校验每个任务存在；删除任务时会同步清理数组中的引用。迁移会清空旧记录中的跨任务来源 ID，移除失效的任务 ID，并从现有关联补齐遗漏的 ID。

## 第一阶段任务表补充

迁移 11 参照 ARTEX 增加人工任务的生命周期和目录字段，并建立 `task_archives`、`task_templates`、`task_relations`。已有任务的首次启动、当前暂停和停止时间从任务活动记录回填。任务关系用于人工引用，支持双向任务外键并限制自引用。归档表记录归档元数据，模板表保存人工任务的说明和目标。迁移 19 起，探索图改为 ARTEX 的方向：`tasks.exploration_id` 唯一指向 `explorations`，`explorations` 不再保存 `task_id`；新任务同时创建一条 `state=origin` 的事实节点作为探索根。

详细定义见 `pentora/tasks/schema.py`。

## 第四阶段离线工具与证据

迁移 12 建立 `tools`、`tool_usage`、`traffic_evidence_snapshots`，沿用 ARTEX 的列名和 PostgreSQL 类型。PENTORA 增加 `task_evidence_snapshots` 保存证据归属。数据库约束将工具目录限制为内置工具，运行入口从代码中的离线工具注册表加载适配器。

| 方法和路径 | 用途 |
| --- | --- |
| `GET /api/tools` | 查看内置工具、启用状态和参数 JSON Schema。 |
| `PUT /api/tools/{tool_key}/status` | 设置内置工具的启用状态。请求体包含布尔字段 `enabled`。 |
| `POST /api/tasks/{task_id}/tools/{tool_key}/run` | 运行工具。对 `sha256_text` 传入 `{"arguments":{"text":"hello"}}` 可获得摘要、字节数和调用记录 ID；采集工具可额外传入 `node_id`、`intent_id` 和 `complete_intent`。 |
| `GET /api/tasks/{task_id}/tool-usage` | 分页查看调用记录，包括成功、失败和越界拒绝。 |
| `POST /api/tasks/{task_id}/evidence` | 登记已有流量的证据元数据。URL 作为记录保存，请求头与响应头应填写脱敏文本。 |
| `GET /api/tasks/{task_id}/evidence` | 查看任务证据列表。 |
| `GET /api/tasks/{task_id}/evidence/{snapshot_id}` | 查看本任务的一条证据详情。 |
| `GET`、`POST /api/tasks/{task_id}/evidence/{snapshot_id}/reviews` | 查询或追加人工审核。新增时填写 `decision`（`accepted` 或 `needs_changes`）和 `reason`。 |

离线工具目录、适配器和接口位于 `pentora/tools/`，证据导入和审核位于 `pentora/evidence/`。迁移 13 创建 `evidence_reviews`，按任务和证据关联保存人工审核历史。参考 [ARTEX schema.sql](https://github.com/BaaRai/ARTEX/blob/3cb06383fd99ffe7686abe1d375de11da7cfad54/db/schema.sql)。

### 本地进程与任务资产审批

- `sha256_text_process` 使用 Linux 上的 `/usr/bin/sha256sum` 计算提交文本的摘要。参数格式与 `sha256_text` 相同。命令从标准输入读取文本，三秒超时，进程失败时接口返回 503。
- `GET /api/tasks/{task_id}/assets/{asset_id}/approvals` 查询该任务和资产的人工审批历史。
- `POST /api/tasks/{task_id}/assets/{asset_id}/approvals` 追加人工决策。请求填写 `decision`（`approved` 或 `rejected`）和 `reason`，资产须已关联到任务。解除关联后仍可查询已有审批。
- 迁移 14 建立 `task_target_approvals`。这张 PENTORA 扩展表以任务和资产外键记录审批对象。
- `GET /api/tasks/{task_id}/assets/{asset_id}/scope-review` 将已关联资产的域名、IP、CIDR 或 URL 与任务范围对照，并返回各标识匹配的范围条目 ID。只有每个已登记标识都匹配时才返回 `matches_declared_scope: true`。该结果供人工审核使用。

## 第一至四阶段补充

迁移 15–18 分别补充任务环境、CIDR/URL 资产与 URL 范围、Intent 与执行/证据关联、工具输出 Schema；迁移 19–30 进一步按 ARTEX 对齐任务/探索关系、节点类型与租约、任务模板、索引、Agent 审计字段、Engine 事件/运行表、Finding/证据绑定/复测表、协作/报告/归档/通知/LLM/MCP 表，以及常驻执行字段。迁移保留既有 PENTORA 扩展。

### 一、任务环境、上下文与结构化日志

- 迁移 15 创建 `task_environments`，每个任务一条记录：`environment` 是环境标识，`config` 是该任务独立的 JSON 配置。新任务自动获得 `lab`/`{}`，已有任务在迁移时回填。
- `POST /api/tasks` 可传入 `environment` 和 `environment_config`。任务详情、列表和环境接口都会返回这两个字段。
- `GET`、`PUT /api/tasks/{task_id}/environment` 查询或替换环境标识与配置。
- `GET /api/tasks/{task_id}/context` 一次返回任务、环境、结构化任务范围、任务所属公司的范围、探索约束、探索状态和任务资产统计，避免分别读取范围与约束接口。
- 任务生命周期日志改为通过 `extra` 携带 `task_id`、`action`、`status` 等字段。默认文本格式会在消息后附加 `task_id=... action=... status=...` 等 `key=value` 字段；设置 `PENTORA_LOG_FORMAT=json` 后，`pentora.logging.JsonFormatter` 输出包含这些字段的 JSON 行。

### 二、自动化测试

首次运行测试需要安装开发依赖，并提供一个可创建数据库的 PostgreSQL 账号：

```bash
.venv/bin/python -m pip install -r requirements-dev.txt
PENTORA_TEST_PG_DSN='postgresql://user:password@127.0.0.1:5432/postgres' \
  .venv/bin/python -m pytest -q
```

测试会话会用该 DSN 创建 `pentora_test_<随机值>` 数据库，启动 FastAPI 生命周期并执行全部迁移，结束后终止连接并删除测试库。`PENTORA_TEST_PG_DSN` 未设置时回退到 `config.json` 或 `PENTORA_PG_DSN`。测试覆盖任务环境与生命周期、任务选项/分类/补丁/删除、CIDR/URL 资产、根域名与 /24、/48 网段、公司范围归属、发现节点来源、Intent 血缘与 claim 租约、证据引用、目标导入与越界拒绝、DNS/HTTP/靶场清单写回、Planner/Worker/Engine 规划执行、Intent 依赖、工具限流与 target_gate、Engine 事件/运行记录、Goals/Planner/Worker/Main Agent 的 LLM 路径和 fallback、安全响应头/目录列表检查、候选 Finding、证据绑定、受控验证和复测、Skills/Side Question/报告/归档/通知/LLM Recorder/资产补充/MCP 注册与 tools/call、内部图谱工具、Finding 去重，以及 Vue 2 构建资源、前端深链接和平台聚合接口。

### 三、Asset Graph 扩展

- 迁移 16 将 `cidr` 和 `url` 加入资产类型。CIDR 以 `c_segment` 去重，URL 以规范化后的 `url` 去重。URL 会统一协议和主机大小写，移除片段和默认端口，并拒绝带凭据的 URL。
- 资产创建时可省略 `company_id`。服务端按公司范围自动归属：域名匹配最长的公司域名规则，IP/CIDR 匹配最具体且包含该地址的公司网络规则，URL 使用其主机。多个公司在同一精度争用时视为歧义，不做自动归属。若任务本身已归属某个公司且未匹配到更具体的公司范围，则使用任务公司作为归属。自动归属写入 `company_source = 'scope'`；显式传入 `company_id` 仍为 `explicit`。
- 任务资产关联的 `PUT` 请求新增可选 `source_node_id`。该节点必须属于同一任务，关联来源记为 `discovery`，并在任务资产列表中返回 `source` 与 `source_node_id`。原有 `source_summary` 仍用于人工说明。
- 公司范围和任务范围新增 `url` 规则类型，任务范围支持 URL 前缀匹配。

### 四、Exploration Graph 扩展

- Intent 成为 `exploration_nodes` 的一等类型，状态为 `open`、`running`、`paused`、`done`、`blocked`、`exhausted`、`stopped`、`deleted`。节点关系新增 `spawns`（目标派生意图）和 `yields`（意图产出事实/发现）。
- `POST`、`GET /api/tasks/{task_id}/exploration/intents` 创建和查询 Intent；可带 `goal_node_id` 自动建立 `spawns` 边，并可附带资产锚点。`PUT /intents/{node_id}` 更新状态、优先级和说明。
- `tool_usage` 新增 `node_id`、`intent_id`、`status`、`result`、`error`、`duration_ms`、`started_at`、`finished_at`。工具执行结果因此与具体节点/Intent 结构化关联，原始归一化结果保存在 `result` 中。
- 迁移 17 创建 `exploration_evidence_refs`，把任务证据快照关联到探索节点。`PUT`、`DELETE /nodes/{node_id}/evidence/{snapshot_id}` 添加或移除引用，数据库触发器保证节点与证据属于同一任务。
- `GET /api/tasks/{task_id}/exploration/graph` 一次返回 `exploration`、`nodes`、`edges`、`anchors`、`evidence` 和 `results`。`GET /exploration/results` 可按 `node_id` 或 `intent_id` 分页查询执行结果。

### 五、信息收集与工具体系

- 迁移 18 为 `tools` 增加 `output_schema` 和 `category`。每个内置工具同时声明输入模型和独立输出模型，执行入口会用输出模型校验归一化结果；不匹配时记录失败调用并返回 502。
- `POST /api/tasks/{task_id}/targets/import` 批量导入授权目标。支持域名、IP、CIDR 和 URL，自动识别类型并写入结构化任务范围，可标记来源为 `manual`、`agent` 或 `auto`。`POST /api/tasks/{task_id}/scope/check` 对任意目标返回允许状态和命中的范围条目 ID。
- 新增采集适配器：`dns_lookup` 使用本地解析器；`http_probe` 只执行 GET/HEAD，不跟随重定向，返回状态码、标题、服务端和长度摘要；`lab_inventory` 将本地靶场资产清单归一化为资产写入。三者都声明可校验的目标集合。
- 工具执行在调用适配器前加载任务范围和公司范围，逐个目标判断。任一目标越界时整次调用被拒绝并返回 403，同时写入 `tool_usage.status = 'rejected'` 的审计记录，适配器不会被执行。
- 采集成功后，`pentora/tools/pipeline.py` 在同一事务中把结果写入双图：资产去重/补全并关联任务（来源节点为本次事实）、建立 `resolves_to`/`hosted_on`/`in_network` 等关系、创建 `fact` 节点并锚定资产、写入 `activity` 活动，原始结果通过 `tool_usage.result` 和事实载荷中的 `tool_usage_id` 关联。传入 `intent_id` 时自动建立 `intent --yields--> fact`，`complete_intent` 为真时把 Intent 置为 `done`。
- 新增 Agent 内部图谱工具：`list_assets`、`insert_assets`、`list_facts`、`record_fact`。它们通过 `ToolExecutor` 执行，使用 `ToolRuntime` 上下文访问当前 task/exploration，供多个 Worker 共享资产和 Fact。
- 新增 MCP 执行工具：`mcp_list_tools` 查询缓存，`mcp_call` 通过 JSON-RPC `tools/call` 调用本地 MCP Server；仍然经过统一范围/策略/审计入口。
## 与 ARTEX 源码对齐（迁移 19–30）

本次以 ARTEX `db/schema.sql`、`db/tasks.go`、`db/assets.go`、`db/exploration.go` 为基准，补齐了第一至四阶段的核心字段和逻辑。

### 任务与探索关系

- `tasks.exploration_id` 唯一且非空，`explorations` 删除 `task_id`；创建任务时先创建探索记录和 `state=origin` 的根事实，再写入任务，三者处于同一事务。根事实的摘要、描述和目标与 ARTEX 的 origin fact 一致。
- 任务补充 `queued`、`queued_at`、`queue_mode`、`plan_heartbeat_seconds`、`plan_quiet_mode`、`target_gate`、`llm_chain_revision`、`llm_rotate`、`end_reason`、`exploration_id` 等 ARTEX 字段；`paused` 从生成列改为可写布尔列，`status` 允许 `done`、`failed`、`timeout`（并保留 PENTORA 原有的 `stopped`）。
- `POST /api/tasks` 支持 `category_id`、`company_id`、`timeout_seconds`、`plan_heartbeat_seconds`、`plan_quiet_mode`、`coverage_enabled`、`target_gate`、`parent_ref`；`PATCH /api/tasks/{id}` 支持改名、分类、置顶、静默规划和目标审批开关；`DELETE /api/tasks/{id}` 删除任务及其探索记录。
- 新增任务分类 CRUD：`GET`、`POST /api/task-categories`，`PUT`、`DELETE /api/task-categories/{id}`。
- 任务首次启动时写入 `first_run_at` 和基于 `timeout_seconds` 的 `deadline_at`；暂停后恢复会把暂停时长补回截止时间。

### 探索节点与 Intent

- 节点类型补齐 `begin`、`digest`，状态补齐 `paused`、`superseded` 等 ARTEX 取值；`payload`/`state` 使用数据库默认值，`origin` 改为可空。
- 原先只读的 `cold_since_round`、`last_heartbeat_at`、`unclaim_token` 改为真实可写列，支撑 Intent claim 租约。
- 新增 `POST /intents/{id}/claim`、`/heartbeat`、`/settle`：claim 写入 owner、token 和心跳；settle 只接受终态并清理租约；过期 token 返回 409。
- 创建任意节点可带 `anchor_asset_ids`，服务端校验资产存在并写入锚点；创建 Intent 可带 `origin`，默认 `planner`。

### 资产归属与补充

- IP 资产自动计算 `/24`（IPv4）或 `/48`（IPv6）的 `c_segment`。
- 子域名通过 `publicsuffix2` 计算可注册根域（`.test` 等未收录 TLD 回退到最后两级），并自动创建根域资产；采集流水线会把根域一并关联到任务。
- 公司归属在域名、IP/CIDR 之后增加 ICP 精确匹配。
- URL 规范化与 ARTEX 一致：小写 scheme/host、去掉用户信息和片段、去掉根路径末尾 `/`；重复采集时合并 `bound_domains`、`technologies`、`record_value` 和 `extra`，而不是覆盖。
- 补齐任务资产关联、任务范围、公司范围、任务状态、节点、边、活动等 ARTEX 索引。

### 工具与审计

- `tool_usage` 去掉指向任务、探索、工具、节点的外键，保留 ARTEX “调用统计不随对象删除而消失”的行为；节点/Intent 仍由触发器校验属于同一探索。
- PENTORA 保留的扩展字段：`tasks.scope` 文本、`assets` 的 `cidr`/`url` 类型、公司/任务范围的 `url` 规则、`tools.output_schema`/`category`、`tool_usage` 结果列、任务证据与审核表。
- 第一至四阶段没有 agent 提示词或 prompt 模板，因此本次没有需要翻译的英文提示词；后续实现 Goals/Planner/Worker 时再按中文提示词接入。
## Agent、执行安全与 Engine（阶段 5–7）

Agent 代码位于 `pentora/agents/`，按角色和基础设施拆分：

```
agents/
  contracts.py          # IntentDraft、PlanResult、WorkerResult
  context.py            # 任务/探索/资产/范围快照
  store.py              # Intent 创建、claim/settle、心跳、事件、运行记录
  goals/
    agent.py            # Goals：目标拆解与约束提取
    prompts.py          # 中文 Goals 提示词
  planner/
    agent.py            # PlannerAgent：多轮工具规划
    prompts.py          # 上下文渲染
  worker/
    worker.py           # claim/心跳/settle + WorkerAgent
    agent.py            # WorkerAgent：多轮工具执行
    tools.py            # TOOLS -> OpenAI function schema
    prompts.py          # 中文 WorkerAgent 提示词
  main_agent.py         # Main Agent 操作者交互
  engine/
    supervisor.py       # 进程级 Engine / TaskSupervisor
    runner.py           # planner_loop + claim_sweep_loop + worker_loop
    inbox.py            # TaskInbox / debounce
  providers/
    base.py             # LLMProvider 协议
    deepseek.py         # DeepSeek OpenAI-compatible Provider（chat）
  service.py            # 应用服务
  routes.py             # Agent HTTP API
  schema.py             # agent_runs / agent_events / tool_usage 状态迁移
```

### 阶段 5：执行安全与审计

- `ToolPolicy`（`pentora/governance/policy.py`）在工具执行前检查：
  - 工具 allowlist：`PENTORA_TOOL_ALLOWLIST`；
  - 任务状态：Agent 执行要求任务为 `running`；
  - 每个任务每分钟调用上限：`PENTORA_TOOL_RATE_LIMIT`；
  - 每个任务并发工具上限：`PENTORA_TOOL_MAX_CONCURRENCY`；
  - 单次工具最长执行时间：`PENTORA_TOOL_TIMEOUT_SECONDS`；
  - `target_gate=true` 时，Intent 锚定资产必须存在最近一次 `approved` 审批。
- 工具调用先写入 `tool_usage.status='running'`，结束后更新为 `success`、`error`、`timeout`、`rejected`、`rate_limited` 或 `blocked`，因此执行中的调用也可见、可审计。
- 执行中任务被暂停/停止时，结果写回前再次检查任务状态，不把结果写入双图。
- 工具调用仍统一经过 `ToolExecutor`，记录 `agent_key`（worker 身份）、`node_id`、`intent_id`、原始结果、错误和耗时。
- 证据导入、审批历史和 `tool_usage` 查询接口保持可用。

### 阶段 6：事件驱动 Agent Engine

- `TaskSupervisor` 为每个任务维护一个 `TaskRunner`，启动 planner、claim-sweep 和 N 个 worker 线程。
- `POST /agents/run` 立即返回 202 和 run_id；`agent_runs.checkpoint` 记录轮次、事件、活跃 Intent、Goal 状态和决策。
- Worker 完成/新 Finding/新资产通过 `TaskInbox` 唤醒 Planner，0.8 秒 debounce 合并后规划。
- `agent_events` 记录 `plan.completed`、`worker.result`、`finding.created`、`asset.discovered`、`intent.reclaimed`。
- Planner 是 `PlannerAgent`：多轮工具调用（graph_overview / add_intent / prove_goal / add_hint）。
- Worker 是 `WorkerAgent`：一个 Intent 内多轮工具调用，工具结果回注模型。
- 结束由 Goal 驱动：`prove_goal` 把 Goal 置为 `met`；无 open Goal 且无活跃工作才 `done`。
- `/agents/round` 直接使用 `PlannerAgent` + worker 池，不再走 LangGraph。

### 阶段 7：核心 Agent 角色

- **Goals**：`POST /goals` 通过 DeepSeek/LLM 将任务目标拆成 goal 和 allow/deny 约束；模型不可用时回退为任务 goal 的单目标。
- **Planner**：`PlannerAgent` 通过多轮工具调用读取探索图、创建 Intent、证明 Goal；必须有 chat-capable Provider。
- **Worker**：`WorkerAgent` 在一个 Intent 内多轮调用工具、读取观察后再决策；没有 chat-capable Provider 时直接失败，不回退旧实现。
- **Main Agent**：`POST /message` 结合当前探索上下文回答操作者问题，并记录 `main_message` 活动；无模型时返回任务状态摘要。
- **Context**：`context.py` 提供任务、goal、fact、intent、资产、范围、约束和锚点的统一快照；Planner/Worker/Main Agent 的中文提示词都在对应 `prompts.py`。

### DeepSeek 配置

`config.json`（已被 `.gitignore` 忽略）或环境变量配置：

```json
{
  "llm": {
    "api_key": "replace-with-your-deepseek-api-key",
    "base_url": "https://api.deepseek.com",
    "model": "deepseek-chat",
    "timeout_seconds": 60,
    "temperature": 0.2
  }
}
```

环境变量：`PENTORA_LLM_API_KEY`、`PENTORA_LLM_BASE_URL`、`PENTORA_LLM_MODEL`、`PENTORA_LLM_TIMEOUT_SECONDS`、`PENTORA_LLM_TEMPERATURE`。没有配置密钥时自动使用确定性规则策略。API 密钥不会写入代码或日志。

### Agent API

路径以 `/api/tasks/{task_id}/agents` 开头，执行类接口要求任务处于 `running`：

| 方法和路径 | 用途 |
| --- | --- |
| `GET /status` | 查看 goal/fact/intent/覆盖资产统计和 LLM 状态 |
| `POST /goals` | 运行 Goals，拆解目标和约束 |
| `POST /plan` | 运行一轮 Planner，生成 Intent |
| `POST /worker` | 领取并执行一个 Intent；可传 `owner`、`intent_id`、`retries` |
| `POST /round` | 一轮 Planner + 多个 Worker，`max_workers` 为 1–8 |
| `POST /run` | 启动常驻执行，立即返回 202 和 run_id；后台 runner 持续推进到终止 |
| `POST /message` | Main Agent 回答操作者问题 |
| `GET /events` | 分页查询 Agent 事件 |
| `GET /runs` | 分页查询 Engine 运行记录 |

迁移 27 建立 `agent_runs`、`agent_events`，扩展 `tool_usage` 状态并增加执行中索引；迁移 26 允许记录 `agent_key`。Agent 的工具调用始终经过统一执行入口，不能绕过范围校验、策略检查和审计。

迁移 30 增加常驻执行字段：`agent_runs.lease_owner`、`heartbeat_at`、`checkpoint`、`cancel_reason`，把 `max_rounds` 上限放宽到 1000，并允许 `queued`/`interrupted` 状态。

`POST /run` 由进程级 `TaskSupervisor` 托管：接口立即返回 202 和 run_id，后台 Planner 线程与 Worker 线程池通过任务 inbox 事件驱动；Worker 完成/Finding/资产变化会唤醒 Planner，经 0.8 秒 debounce 合并后规划，并写 `checkpoint`。服务启动时 `recover()` 会把遗留的 `running`/`queued` run 标记为 `interrupted`，对仍处于 `running` 的任务创建新 run 继续；正常关闭会把 run 置为 `paused`，下次可用 `POST /run` 继续。

并发任务上限由 `PENTORA_MAX_RUNNING_TASKS`（默认 4）控制；runner 心跳由 `PENTORA_AGENT_HEARTBEAT_SECONDS`（默认 30 秒）、Planner 巡检由 `PENTORA_PLANNER_HEARTBEAT_SECONDS`（默认 300 秒）、事件合并窗口由 `PENTORA_PLANNER_DEBOUNCE_SECONDS`（默认 0.8 秒）控制。

## 阶段 8：安全检测与受控验证

### 安全检查工具

新增 `tools/security.py`，全部为低影响、只读检查：

| 工具 | 用途 |
| --- | --- |
| `web_security_headers` | 检查 CSP、HSTS、X-Frame-Options、X-Content-Type-Options、Referrer-Policy、Permissions-Policy 等响应头 |
| `service_baseline` | 检查本地授权目标的 TCP 服务可达性和有限 banner |
| `lab_vulnerability_case` | 在本地隔离靶场执行受控检查用例：`security_headers`、`directory_listing`、`debug_page` |

所有工具都经过统一 `ToolExecutor`：范围校验、allowlist、限流、并发限制、超时和审计同样适用。`lab_vulnerability_case` 额外要求任务环境为 `lab*` 或 `network=isolated/lab`，否则返回 403 并记录 `blocked` 审计。

### Candidate Finding

- 安全工具发现候选问题时，流水线创建：
  - `fact` 节点（检查事实和原始观察）；
  - `finding` 节点，初始状态 `candidate`；
  - `findings` 行，初始 `status='unconfirmed'`、`verification_status='unverified'`；
  - `intent --yields--> finding`、`fact --proves--> finding`；
  - 资产锚点、`finding_candidate` Activity，以及 `tool_usage` 原始结果。
- Finding 字段包括 `vulnclass`、`name`、`severity`、`summary`、`evidence`、`trigger`、`confidence`、`asset_ids`、`worker` 和验证状态。
- 工具返回的单一提示不会直接标记为已确认漏洞；只有人工或后续验证接口才能把状态改为 `confirmed`。

### Finding API

路径以 `/api/tasks/{task_id}/findings` 开头：

| 方法和路径 | 用途 |
| --- | --- |
| `GET /` | 分页查询，可按 `status`、`verification_status` 过滤 |
| `POST /` | 人工登记候选 Finding |
| `GET`、`PUT /{finding_id}` | 查看或修改 Finding |
| `POST /{finding_id}/verify` | 受控验证：`confirmed`、`false_positive` 或 `inconclusive` |
| `GET`、`POST /{finding_id}/evidence` | 查看或绑定任务证据快照 |
| `GET`、`POST /{finding_id}/retests` | 查看或登记复测记录 |

确认时 Finding 节点变为 `confirmed`；误报时变为 `dismissed`；不确定时保留 `unconfirmed`。证据绑定使用 `finding_traffic_bindings`，复测使用 `finding_retests`。

迁移 28 建立 `findings`、`finding_traffic_bindings`、`finding_retests`，允许 `finding` 节点的 `candidate`/`unconfirmed` 状态，并为工具目录增加 `security` 分类。

### 已验证的端到端检查

在本地 HTTP 靶场上实际执行：

```text
web_security_headers -> missing 6 headers -> finding 1 (unconfirmed, 60%)
lab_vulnerability_case(directory_listing) -> detected -> finding 2 (unconfirmed, 75%)
verify(finding 1, confirmed) -> status=confirmed, verification_status=verified
```

测试覆盖安全响应头、目录列表检测、非 lab 环境阻断、Finding 查询/验证、证据绑定和复测登记。
## 阶段 9：Agent 协作增强与结果交付

### LLM Pool / Recorder

- `agents/providers/pool.py` 提供有序 Provider 池和失败切换。
- `agents/providers/recording.py` 记录每次 LLM 调用的任务、用途（goals/planner/worker/main_agent）、模型、状态、延迟和错误，不保存密钥或完整提示词。
- `agents/llm_context.py` 使用 `contextvars` 在 Goals、Planner、Worker、Main Agent 调用处标注任务和用途。
- API：
  - `GET /api/llm/calls`
  - `GET /api/llm/profiles`

### Skills

- 新增 `skills`、`skill_usage` 表。
- `GET`、`POST /api/skills`，`PUT`、`DELETE /api/skills/{key}`，`POST /api/skills/{key}/use`。
- 启用中的 Skills 会进入 `TaskContext`，并在 Planner/Main Agent 的中文提示词上下文中提供给模型，作为可复用知识。

### Side Question

- `POST /api/tasks/{task_id}/side-questions` 使用 Main Agent 回答操作者补充问题，并写入 `side_questions`。
- `GET /api/tasks/{task_id}/side-questions` 查询历史。

### Asset Enrichment

- `POST /api/tasks/{task_id}/assets/{asset_id}/enrich` 创建异步补充任务，默认按资产类型选择 `dns_lookup`、`http_probe` 或 `service_baseline`。
- `GET /api/tasks/{task_id}/enrichment-jobs` 查看状态、结果和错误。
- 补充任务仍走统一 `ToolExecutor`，受范围、限流和审计约束。

### Retester

- `POST /api/tasks/{task_id}/findings/{finding_id}/retest` 对已有 Finding 执行受控复测。
- 复测目标优先取证据快照 URL，其次取资产 URL；根据 `vulnclass` 选择 `security_headers`、`directory_listing` 或 `debug_page` 用例。
- 复测结果写入 `finding_retests`，verdict 为 `reproduced`、`fixed` 或 `inconclusive`，并生成通知。
- 复测同样要求 lab 环境，并经过 `ToolExecutor`。

### 报告

- `POST /api/tasks/{task_id}/reports` 生成 Markdown 报告并保存到 `task_reports`。
- 报告包含任务、环境、授权范围、资产、Finding、证据、Intent、工具调用和最近活动，可追溯到任务、资产、活动和证据。
- `GET /api/tasks/{task_id}/reports`、`GET /api/tasks/{task_id}/reports/{id}` 查看。

### 归档

- `POST /api/tasks/{task_id}/archive` 生成任务快照，写入 `task_archives` 和 `task_archive_snapshots`。
- 快照包含任务、环境、范围、探索节点/边/锚点、任务资产、Finding 和证据快照 ID。
- `GET /api/tasks/{task_id}/archive` 重新查看，`GET /api/archives` 列出归档。

### 通知与 MCP

- `notifications` 表记录 Finding 验证、复测、报告和归档事件。
- `GET /api/notifications`、`POST /api/notifications/{id}/read`。
- `mcp_servers`、`mcp_tools_cache` 提供本地 MCP 服务注册和 `tools/list` 发现；MCP URL 仅允许 localhost/127.0.0.1/::1。
- `mcp_call` 工具已支持 JSON-RPC `tools/call`，调用结果进入 `tool_usage` 审计；目前是通用代理，尚未把每个 MCP 工具展开成独立的动态工具 Schema。

### 已验证的协作流程

在 task 2 上实际执行：

```text
Skills 创建
Side Question -> Main Agent 回答并记录 llm_calls
报告生成 -> task_reports + notification
任务归档 -> task_archives + snapshot + notification
Finding 2 自动复测 -> finding_retests.verdict=reproduced + notification
LLM Recorder 记录 main_agent 调用
```

迁移 29 建立 `llm_calls`、`skills`、`skill_usage`、`side_questions`、`asset_enrichment_jobs`、`task_reports`、`task_archive_snapshots`、`notifications`、`mcp_servers` 和 `mcp_tools_cache`。
## 阶段 10：Web 操作界面与本地部署

### 启动

```bash
cd /home/wang/code/PENTORA
./scripts/dev-up.sh
```

脚本会：

1. 从 `config.example.json` 创建 `config.json`（如果不存在）；
2. 启动 Docker PostgreSQL；
3. 创建/复用 `.venv`；
4. 安装运行依赖；
5. 启动 PENTORA。

访问：

```text
UI:  http://127.0.0.1:8787/ui/
API: http://127.0.0.1:8787/docs
```

停止数据库：

```bash
./scripts/dev-down.sh
```

运行测试：

```bash
./scripts/test.sh
```

### Web UI

前端位于项目根目录 `frontend/`，使用 **Vue 2.7 + Vite**，源码按 `src/components`、`src/views`、`src/api.js` 拆分。构建产物 `frontend/dist/` 由 FastAPI 在 `/ui/` 提供。

前端开发：

```bash
cd frontend
pnpm install
pnpm dev       # http://127.0.0.1:5173，/api 代理到 8787
pnpm build     # 更新 frontend/dist
```

`frontend/dist` 是后端部署所需的构建产物；修改 Vue 源码后必须重新构建。

- 任务列表、新建任务、启动/暂停/恢复/停止/删除；
- 任务概览、Agent 状态、事件时间线和运行记录；
- 授权范围查看和目标导入；
- Asset Graph 关系图与资产列表；
- Exploration Graph 节点/边可视化；
- 工具目录启用/停用与调用审计；
- Finding 列表、确认/误报/不确定验证、证据绑定和复测；
- Markdown 报告生成、查看和下载；
- 归档生成、快照查看和通知；
- 系统信息、Skills 和 MCP 注册；
- LLM 调用记录。

### 平台聚合接口

为减少前端多次请求，新增：

| 接口 | 用途 |
| --- | --- |
| `GET /api/system` | 版本、迁移、任务/资产/发现/工具计数、LLM 状态 |
| `GET /api/tasks/{id}/dashboard` | 任务、环境、范围、约束、计数、事件、运行和通知 |
| `GET /api/tasks/{id}/asset-graph` | 当前任务资产和资产关系 |
| `GET /api/tasks/{id}/timeline` | 活动和 Agent 事件合并时间线 |
| `GET /api/asset-relations` | 全局资产关系分页查询 |

### 验收路径

1. 打开 `/ui/`；
2. 新建任务并填写目标、授权说明和 lab 环境；
3. 启动任务；
4. 在概览中运行 Goals、Plan、Round 或 Run；
5. 在资产和探索图查看关系；
6. 在工具与审计中查看调用；
7. 在发现项中验证或复测；
8. 生成并下载 Markdown 报告；
9. 生成归档并查看快照。

前端是独立的 Vue 2 项目：开发时运行 `pnpm dev`，由 Vite 代理 `/api`；发布时运行 `pnpm build`，FastAPI 直接服务 `frontend/dist`。后端聚合接口不依赖前端框架。

## 文档索引

- [ARTEX 源码与 PENTORA 原型差距分析](docs/ARTEX_GAP_ANALYSIS.md)
- [PENTORA → ARTEX 等价实现路线图](docs/ARTEX_EQUIVALENCE_ROADMAP.md)
- [核心执行链差距与新目标定义](docs/CORE_AGENT_CHAIN_GAP_ANALYSIS.md)
- [M0：常驻执行内核](docs/M0_RUNTIME.md)
- [M1：事件驱动运行时](docs/M1_EVENT_DRIVEN.md)
- [M1.5：WorkerAgent 多轮工具循环](docs/M1_5_WORKER_AGENT.md)
- [M1.6：探索链路对齐 ARTEX](docs/M1_6_LOOP_PARITY.md)
- [阶段 1–10 实现审计](docs/STAGE_1_10_AUDIT.md)
- [Agent 模块说明](pentora/agents/README.md)
- [Findings 模块说明](pentora/findings/README.md)
- [Web 后端读模型](pentora/web/README.md)
- [Vue 2 前端项目](frontend/README.md)