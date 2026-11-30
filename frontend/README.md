# PENTORA Frontend

Vue 2.7 + Vite 单页控制台。

```
frontend/
├── index.html
├── package.json
├── pnpm-lock.yaml
├── vite.config.js
├── src/
│   ├── main.js
│   ├── App.vue
│   ├── api.js
│   ├── styles.css
│   ├── components/
│   │   ├── CreateTaskDialog.vue
│   │   ├── DetailDialog.vue
│   │   ├── GraphView.vue
│   │   └── TaskSidebar.vue
│   └── views/
│       ├── OverviewView.vue
│       ├── AssetsView.vue
│       ├── ExplorationView.vue
│       ├── FindingsView.vue
│       ├── ToolsView.vue
│       ├── ReportsView.vue
│       ├── ArchiveView.vue
│       └── SettingsView.vue
└── dist/                  # pnpm build 产物，由 FastAPI /ui/ 提供
```

## 开发

```bash
pnpm install
pnpm dev
```

Vite 默认在 `http://127.0.0.1:5173`，并将 `/api`、`/health`、`/docs` 代理到 `http://127.0.0.1:8787`。

## 构建

```bash
pnpm build
```

输出到 `dist/`。PENTORA 后端通过 `StaticFiles` 挂载 `frontend/dist` 到 `/ui/`，因此生产/联调环境更新前端后需要重新构建。

## 技术选择

- Vue 2.7.16（Options API）
- Vite 5 + `@vitejs/plugin-vue2`
- 原生 SVG 关系图，不依赖图可视化库
- 同源 `/api`，无需 CORS
- 无 Vue Router：任务内标签由 `App.vue` 的 `tab` 状态控制；支持 `?tab=assets` 等深链接

## 页面

- 任务创建、生命周期控制
- Agent Goals/Plan/Round/Run
- 概览、事件时间线、运行记录
- Asset Graph 与资产清单
- Exploration Graph
- 工具启停与调用审计
- Finding 验证、复测、证据绑定
- 报告生成/查看/下载
- 归档快照与通知
- Skills、MCP、LLM 调用记录
