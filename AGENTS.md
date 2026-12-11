# AGENTS.md

本文件为在本仓库中工作的 AI Agent 与开发者提供架构上下文、常用命令、契约同步规则与安全边界说明。

## 1. 项目概述

**Remote Browser Pool (RBP)** 是一个远程浏览器资源池平台，由中央控制平面（REST API + WSS 控制/CDP 网关）、主动出站的 Windows 浏览器节点 Worker、共享协议包、独立 Python Client SDK 与 Vue 3 管理控制台组成。

- **当前演进状态**：
  - V1 平台能力已完成并归档，正式基线规范位于 `openspec/specs/`（归档记录在 `openspec/changes/archive/2026-12-11-add-rbp-v1-platform/`）。
  - V1.1 / V2 演进（工件传输、Profile 快照备份、页面回显 Screencast、观察者授权、人工接管、多 Gateway 扩容）处于活跃变更 `openspec/changes/add-rbp-v2-viewer-and-evolution/` 中。
  - 上层设计参考文档位于 `reference/01-总体架构设计说明书.md` 与 `reference/02-详细需求规格说明书.md`。

## 2. 仓库结构

Python 工作区由根 `pyproject.toml`（`uv` workspace）统一管理，前端控制台为独立 `pnpm` 项目：

| 路径 | 角色 | 技术栈 / 入口 |
|---|---|---|
| `packages/rbp-protocol/` | 共享协议信封、16 种控制消息 Payload、错误码、状态机与 JSON Schema 导出 | Python `>=3.11`，Pydantic v2（严格 `mypy`） |
| `packages/rbp-sdk/` | 独立同步/异步 Python Client SDK（**不得依赖 `browser-use`**） | Python `>=3.11`，`httpx`（严格 `mypy`） |
| `services/control-server/` | 中央服务，拆分为 `rbp-api`（REST/调度/租约/截图/Leader 后台任务）与 `rbp-hub`（节点控制 WSS/数据隧道/CDP 网关/内部 RPC） | Python `>=3.13`，FastAPI、SQLAlchemy 2 Async、Alembic、PostgreSQL 16；CLI：`rbp-api`、`rbp-hub`、`rbp-control` |
| `services/windows-worker/` | Windows 节点 Worker：管理 Chrome for Testing 实例、本地 SQLite 状态、主动出站 WSS 控制与隧道、本地诊断 API 与压测工具 | Python `>=3.13`，FastAPI、`websockets`、`pywin32`、`psutil`、`watchfiles`；CLI：`rbp-worker` |
| `web/admin-console/` | 管理控制台 SPA（部署于 `/console/`） | Node 22、`pnpm` 10、Vue 3、TypeScript、Element Plus、Pinia、Vite、Vitest |
| `tests/` | 跨组件兼容测试、控制台 E2E 与 UAT（故障注入、安全回归、压测、Compose E2E） | `tests/compat/`、`tests/console/`、`tests/uat/` |
| `deploy/` | Docker Compose、Nginx/Traefik 反代配置、Prometheus 告警及单测、PG 备份恢复脚本、Windows 安装脚本与节点压测脚本 | `deploy/docker-compose.yml` 等 |
| `docs/` | 部署、网关、节点协议、运维手册、OpenAPI 导出（`docs/openapi.json`）、协议 Schema（`docs/protocol/`）与验收报告 | Markdown / JSON |
| `openspec/` | OpenSpec 规范基线（`specs/`）与活跃变更（`changes/`） | Spec-driven workflow |
| `poc/` | V1 开发前的 PoC-1..6 验证工程（已冻结；CI 仍调用 `poc/install_cft.py` 下载固定版本 CfT） | 独立 `poc/pyproject.toml` |

## 3. 核心架构与不可破坏的安全边界

改动代码时必须遵守以下核心不变量：

1. **双平面拆分与路由隔离**：
   - `rbp-api`（默认 `:8000`）：`/api/*` REST 接口、调度队列、租约扫描、数据保留清理（通过 PostgreSQL advisory lock 选主）。
   - `rbp-hub`（默认 `:8001`）：`/ws/v1/nodes/control`、`/ws/v1/nodes/tunnel`、`/cdp/connect?ticket=...` 及仅限内网的 `/internal/*` RPC。
   - 边缘反代（Nginx / Traefik）**必须拦截 `/internal/*` 返回 `404`**，且访问日志禁止记录 query string（避免泄露 `?ticket=`）。
2. **Windows Worker 仅主动出站 & 交互式会话**：
   - 中央服务**绝不**向 Windows 节点发起入站连接；Worker 仅需出站 HTTPS/WSS 443。
   - Worker 必须运行在交互式用户登录会话（`InteractiveToken` 计划任务），禁止以 Session 0 `LocalSystem` 服务运行；节点凭据使用用户作用域 DPAPI 加密存储在 `node-credential.bin`。
   - **禁止 SSRF / 任意端口转发**：`OPEN_TUNNEL` Payload 严禁包含 `host`/`port`/`target_port`/`url`/`ws_url`/`path`/`cdp_url` 等地址字段；Worker 只能按 `instance_id` 解析本地 `ws://127.0.0.1:<port>/devtools/browser/<guid>`。
3. **协议、租约 Fencing 与网关限制**：
   - 控制协议版本 `1.0`（同 major 忽略未知可选字段 `extra="ignore"`，跨 major 拒绝）；单条控制帧上限 `256 KiB`（截图与 CDP 流量不得走控制通道）；所有命令类消息必填 `deadline_at`（RFC 3339 UTC）。
   - 单租约最多 1 条活跃可写 CDP 连接（新连接顶替旧连接并关闭旧连接码 `4409`）；`lease_epoch` 严格单调 fencing；CDP 票据一次性使用且数据库仅存 HMAC-SHA256 摘要。
   - CDP 网关默认单帧上限 `32 MiB`（超限关 `1009`），且 `cdp_gateway.buffer_limit_mb >= 2 * cdp_gateway.max_message_mb`（默认 `64 MiB`）。
4. **敏感信息脱敏与审计链**：
   - 日志使用 `structlog` JSON 输出并自动脱敏，严禁在日志、报错或测试输出中泄漏明文 API Key（`rbp_*`）、节点凭据（`rbpn_*`）或 CDP Ticket。
   - `audit_events` 维护哈希链（可通过 `rbp-control audit-verify` 校验），任何裁剪或写入不得破坏哈希连续性。
5. **控制台认证与 RBAC**：
   - Admin Console 与 API 同源部署在 `/console/`，登录后由服务端下发 `HttpOnly` `rbp_session` 与可读 `rbp_csrf` Cookie；所有写请求（`POST`/`PUT`/`PATCH`/`DELETE`）必须携带 `X-CSRF-Token`。
   - 权限角色为 `platform_admin`、`project_admin`、`operator`，鉴权必须同时在服务端强制校验。
6. **冻结基线版本（Pinned Runtime Manifest）**：
   - Chrome for Testing: `157.0.8103.78` (`win64`)
   - `browser-use`: `1.0.6`
   - `playwright`: `1.52.0`
   - RBP Control Protocol: `1.0`
   - 升级上述版本前必须通过完整 CDP 兼容回归与 UAT（`tests/compat/test_playwright_cdp.py` 与 `tests/uat/`）。

## 4. 常用开发、检查与测试命令

### Python 工作区

```bash
# 安装全部工作区包与依赖组（dev 默认安装，compat 含 playwright / browser-use）
uv sync --all-packages --group compat

# Lint 与格式检查（ruff 规则：E, F, I, UP, B, ASYNC；忽略 B008；行宽 110）
uv run ruff check .
uv run ruff format --check .

# 静态类型检查（对 protocol 与 sdk 启用严格模式 + pydantic.mypy）
uv run mypy packages/rbp-protocol/src packages/rbp-sdk/src

# 数据库迁移（需可用的 PostgreSQL 16，默认读取 RBP_DATABASE_URL）
uv run --directory services/control-server alembic upgrade head
```

### Python 测试分级

默认测试库连接串为 `RBP_DATABASE_URL=postgresql+asyncpg://rbp:rbp@127.0.0.1:5432/rbp_test`。

```bash
# 1. 纯单元测试（无需 PostgreSQL 或外部服务）
uv run pytest -m "not integration"

# 2. 协议、SDK（非 E2E）、控制面与 Worker 隧道测试（需 PostgreSQL + alembic upgrade head）
uv run pytest packages/rbp-protocol packages/rbp-sdk/tests/test_sdk.py -k "not _e2e_"
uv run pytest services/control-server -k "not real_cft"
uv run pytest services/windows-worker/tests/test_control_and_tunnel.py

# 3. Windows 真实浏览器全量回归与 UAT（Windows + PostgreSQL + CfT 157.0.8103.78）
uv run python poc/install_cft.py --version 157.0.8103.78
# 设置环境变量 RBP_REQUIRE_REAL_BROWSER=1 后执行：
uv run pytest services/windows-worker packages/rbp-sdk/tests/test_sdk.py \
  services/control-server/tests/test_captures_and_admin.py \
  tests/compat/test_playwright_cdp.py \
  tests/uat/test_security_regression.py \
  tests/uat/test_fault_injection.py \
  tests/uat/test_uat_suite.py
```

### 前端 Admin Console (`web/admin-console`)

```bash
pnpm --dir web/admin-console install --frozen-lockfile
pnpm --dir web/admin-console test    # Vitest
pnpm --dir web/admin-console lint    # ESLint (.ts, .vue)
pnpm --dir web/admin-console build   # vue-tsc --noEmit && vite build -> dist/
```

### 运维与部署辅助命令

```bash
# 启动本地全套中央服务（需先构建 web/admin-console/dist 并准备 deploy/certs）
docker compose -f deploy/docker-compose.yml up -d --build

# 初始化平台管理员 / 校验审计哈希链
uv run rbp-control bootstrap-admin --name root-admin
uv run rbp-control audit-verify

# Windows Worker 注册 / 运行 / 节点压测
uv run rbp-worker enroll --token <TOKEN> --api-url https://<gateway> --data-dir C:\RBP-Worker
uv run rbp-worker run
uv run rbp-worker benchmark --chrome-path <path-to-chrome.exe>
```

## 5. 派生契约与 Schema 同步规则

修改以下源定义后，**必须**同步重新生成对应的派生文件并纳入同一变更：

1. **修改 `packages/rbp-protocol/` 消息或错误模型后**：
   ```bash
   uv run python -m rbp_protocol.schema_export
   ```
   更新 `docs/protocol/*.schema.json`，并运行 `uv run pytest packages/rbp-protocol/tests/test_schema_export.py` 验证一致性。
2. **修改 `services/control-server/` REST API 路由或 Pydantic Schema 后**：
   ```bash
   uv run --no-sync python -m rbp_control.openapi_export
   pnpm --dir web/admin-console exec openapi-typescript ../../docs/openapi.json -o src/api/schema.d.ts
   ```
   更新 `docs/openapi.json` 与 `web/admin-console/src/api/schema.d.ts`，再执行 `pnpm --dir web/admin-console build`。
3. **修改 `services/control-server/src/rbp_control/db/models.py` 后**：
   在 `services/control-server/alembic/versions/` 下新增 Alembic 迁移脚本并验证 `alembic upgrade head`。
4. **修改 `deploy/prometheus/alerts.yml` 后**：
   更新并校验 `deploy/prometheus/alerts_test.yml`（可用 `promtool test rules`）。

## 6. 配置与环境变量约定

- **Control Server (`rbp_control.config.ControlSettings`)**：前缀 `RBP_`，嵌套分隔符 `__`（如 `RBP_DATABASE_URL`、`RBP_SERVICE__PUBLIC_BASE_URL`、`RBP_LEASE__TTL_SECONDS`、`RBP_AUTH__SERVER_PEPPER`、`RBP_INTERNAL__RPC_TOKEN`）。支持通过 `RBP_CONFIG_FILE` 指定 YAML，环境变量优先级高于 YAML。
- **Windows Worker (`rbp_worker.config.WorkerSettings`)**：前缀 `RBP_WORKER_`，嵌套分隔符 `__`。支持 `runtime.yaml` 热重载（`max_instances`、`cpu_soft_limit_percent`、`min_free_memory_mb`、`log_level`）。
- **Client SDK (`rbp-sdk`)**：读取 `RBP_BASE_URL`、`RBP_API_KEY`、`RBP_CA_BUNDLE`。

## 7. OpenSpec 与代码约定

- **单一真相源**：状态枚举、状态机流转表与错误码统一定义在 `rbp_protocol` 中，禁止在 `control-server`、`windows-worker` 或 `rbp-sdk` 中重复定义。
- **OpenSpec 工作流**：大中型功能变更优先遵循 `openspec/` 规范（查看 `openspec/specs/` 基线及 `openspec/changes/` 中活跃变更的 `proposal.md`、`design.md`、`specs/`、`tasks.md`）。
- **依赖边界**：`packages/rbp-sdk` 必须保持对 `browser-use` 零依赖；`packages/rbp-protocol` 与 `packages/rbp-sdk` 需兼容 Python `>=3.11` 并保持完整类型注解。
- **勿提交临时目录与产物**：切勿提交 `web/admin-console/dist/`、`deploy/certs/`、`.venv/`、`pytest-of-*/` 或本地 review/pytest/mypy 缓存目录。
