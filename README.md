# 短剧工作室

本项目按[技术设计](docs/technical-design.md)搭建短剧生产平台。[生产流程](docs/production-flow.md)定义业务顺序，[产品设计](docs/product-design.md)描述工作台交互。

## 启动开发环境

安装支持 Linux 容器的 Docker 和 Docker Compose v2.24 或更新版本。在仓库根目录运行：

```powershell
docker compose up --build --wait
docker compose ps
```

需要覆盖本地配置时，将 `.env.example` 复制为 `.env` 后再启动。Compose 默认使用开发凭据，对宿主机发布的端口只绑定到 `127.0.0.1`。

| 入口 | 地址 |
| --- | --- |
| React 工作台 | http://127.0.0.1:5173 |
| Django API | http://127.0.0.1:8000/api/v1/health |
| Django Admin | http://127.0.0.1:8000/admin/ |
| MinIO 控制台 | http://127.0.0.1:9001 |
| PostgreSQL | 127.0.0.1:5432 |

已有安装请先阅读[升级与旧项目退役](docs/production-integration.md#旧项目退役)和[岗位迁移](docs/agent-service-api.md#部署与恢复)。首次启动会构建固定版本的 MinIO 社区版，创建平台和 Agent 的数据库与角色、运行 Django 迁移并初始化私有开发桶。用 `docker compose exec api python apps/backend/manage.py createsuperuser` 创建 Admin 账号。Agent 和 FFmpeg 服务通过 Compose 内网访问。

React 工作台用 Django 账号登录，提供项目列表与创建、任务树与进度、暂停继续、重试和素材库，公开 API 见 [T05 工作台 API 接入](docs/workbench-api.md)。Agent 的管理、运行、模型配置和恢复见 [T07 Agent 服务接入](docs/agent-service-api.md)。平台内置九个专业岗位。首次使用时，按[生产接入说明](docs/production-integration.md#创建项目)为所需岗位选择模型并启动。新建项目时平台自动按岗位分派任务，无需手动填写 Agent ID。

`docker compose down` 停止默认服务并保留数据库和对象。数据库角色和密码在数据卷首次初始化时写入，已有卷上的角色密码需通过 PostgreSQL 更新。

## 本地安装与验证

本机开发使用 Python 3.14、uv、Node.js 24 和 pnpm 11.25.0。建议先启动 Compose，也可使用 `docker compose up -d --wait postgres` 单独启动测试数据库。

在仓库根目录执行后端、文档和原型检查。

```powershell
uv sync --locked
node --test docs/production-flow.test.cjs prototype/prototype.test.cjs
uv run --locked python apps/backend/manage.py check
uv run --locked pytest
```

在 `apps/web` 运行前端命令，让 Corepack 读取该目录的 pnpm 版本声明。已安装指定版本 pnpm 的环境可以直接运行这些 pnpm 命令。

```powershell
Set-Location apps/web
corepack enable
pnpm install --frozen-lockfile
pnpm types:check
pnpm test
pnpm build
pnpm exec playwright install chromium
Set-Location ../..
docker compose -f compose.yaml -f compose.e2e.yaml up --build --wait
Set-Location apps/web
pnpm test:e2e
```

Playwright 使用独立的 `studio-e2e` 栈，启动前请释放开发端口。在仓库根目录用 `docker compose -f compose.yaml -f compose.e2e.yaml down` 停止测试服务。请单独运行测试栈，避免复用生产项目名、卷和凭据。测试栈使用固定模型，Worker 只推进本地任务。`apps/web/e2e/fixture.py` 检查测试标记后创建测试账号、通过管理接口绑定测试模型并给指定测试项目提交固定步骤结果。素材写入私有测试桶。后端两集四镜样例另测 FFmpeg 与 Worker 恢复。

Agent 测试也使用 PostgreSQL 18。可用本地测试角色（需创建和删除测试库的权限），或在开发 Compose 环境借用平台测试角色：

```powershell
$env:AGENT_DB_USER = "studio"
$env:AGENT_DB_NAME = "studio"
$env:AGENT_DB_PASSWORD = "studio-local"
uv run --locked pytest -c apps/agents/pytest.ini apps/agents/tests
```

修改后端 Serializer 或路由后，从仓库根目录生成 OpenAPI 3.1 契约，再进入 `apps/web` 生成前端类型。将生成的文件一起提交。

```powershell
uv run --locked python apps/backend/manage.py spectacular --urlconf studio.public_urls --file contracts/public.yaml --validate --fail-on-warn
uv run --locked python apps/backend/manage.py spectacular --urlconf studio.internal_urls --file contracts/internal.yaml --validate --fail-on-warn
uv run --locked python apps/agents/manage.py spectacular --urlconf agent_service.run_urls --file contracts/agent-runtime.yaml --validate --fail-on-warn
Set-Location apps/web
pnpm types:generate
```

[公开 v1 响应样例](contracts/public-v1.examples.json)由工作台 API 测试生成。接口字段变化后，从仓库根目录设置 `STUDIO_WRITE_PUBLIC_EXAMPLES=1` 运行 `uv run --locked pytest apps/backend/tests/test_workbench_api.py`，提交更新后的样例。
