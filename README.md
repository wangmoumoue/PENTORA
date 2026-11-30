# PENTORA

第一阶段实现 本地文档《执行顺序》和《项目定位》 中的项目基础与任务管理。当前服务维护人工登记的任务及其状态。授权范围以文本形式随任务保存，供人工查阅。`running` 表示任务已标记为启动。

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

Compose 使用 PostgreSQL 16，数据库端口绑定到 `127.0.0.1:5432`，数据保存在 `pentora_postgres_data` 卷中。FastAPI 启动时会执行版本化迁移。默认读取当前目录的 `config.json`，`PENTORA_CONFIG` 可指定其他文件。`PENTORA_PG_DSN`、`PENTORA_PORT`、`PENTORA_LOG_LEVEL` 分别覆盖文件中的设置。

默认监听 `127.0.0.1:8787`。打开 [Swagger UI](http://127.0.0.1:8787/docs) 可创建任务并尝试生命周期操作。

## 任务 API

| 请求 | 行为 |
| --- | --- |
| `GET /health` | 检查服务是否已启动 |
| `POST /api/tasks` | 登记任务。必填 `name`、`goal`、`scope`，可选 `description` |
| `GET /api/tasks` | 查看任务列表 |
| `GET /api/tasks/{id}` | 查看任务详情 |
| `POST /api/tasks/{id}/control` | 提交 JSON，例如 `{"action":"start"}` |
| `GET /api/tasks/{id}/activity` | 查看任务状态变更记录 |

创建后状态为 `created`。`start` 将任务转为 `running`，`pause` 将运行中的任务转为 `paused`，`resume` 将暂停任务恢复为 `running`。`stop` 可从以上三种状态进入终态 `stopped`。不允许的状态转换返回 HTTP 409，未知任务返回 HTTP 404。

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

迁移 11 参照 ARTEX 增加人工任务的生命周期和目录字段，并建立 `task_archives`、`task_templates`、`task_relations`。已有任务的首次启动、当前暂停和停止时间从任务活动记录回填。任务关系用于人工引用，支持双向任务外键并限制自引用。归档表记录归档元数据，模板表保存人工任务的说明和目标；模板的 `intercept_rules` 是固定为空数组的兼容列。探索图仍通过 `explorations.task_id` 建立一对一关联。

详细定义见 `pentora/tasks/schema.py`。

## 第四阶段离线工具与证据

迁移 12 建立 `tools`、`tool_usage`、`traffic_evidence_snapshots`，沿用 ARTEX 的列名和 PostgreSQL 类型。PENTORA 增加 `task_evidence_snapshots` 保存证据归属。数据库约束将工具目录限制为内置工具，运行入口从代码中的离线工具注册表加载适配器。

| 方法和路径 | 用途 |
| --- | --- |
| `GET /api/tools` | 查看内置工具、启用状态和参数 JSON Schema。 |
| `PUT /api/tools/{tool_key}/status` | 设置内置工具的启用状态。请求体包含布尔字段 `enabled`。 |
| `POST /api/tasks/{task_id}/tools/{tool_key}/run` | 运行本地离线工具。对 `sha256_text` 传入 `{"arguments":{"text":"hello"}}` 可获得摘要、字节数和调用记录 ID。 |
| `GET /api/tasks/{task_id}/tool-usage` | 分页查看成功调用。 |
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
- `GET /api/tasks/{task_id}/assets/{asset_id}/scope-review` 将已关联资产的域名与 IP 和人工登记的任务范围对照，并返回各标识匹配的范围条目 ID。只有每个已登记标识都匹配时才返回 `matches_declared_scope: true`。该结果供人工审核使用。
