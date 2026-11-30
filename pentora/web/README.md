# Web 模块

`pentora/web/` 只保留 FastAPI 侧的平台聚合接口：

```
pentora/web/
├── routes.py   # /api/system、dashboard、asset-graph、timeline、asset-relations
└── README.md
```

前端已拆分到项目根目录的 `frontend/`，使用 **Vue 2.7 + Vite** 构建。构建产物 `frontend/dist/` 由 FastAPI 挂载在 `/ui/`，所有请求仍走同源 `/api`。

开发和使用：

```bash
cd frontend
pnpm install
pnpm dev       # Vite 开发服务器，代理 /api 到 8787
pnpm build     # 生成 frontend/dist
```

后端启动时直接读取 `frontend/dist`，因此修改前端后需要重新执行 `pnpm build`。
