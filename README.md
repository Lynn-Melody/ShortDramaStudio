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

首次启动会构建固定版本的 MinIO 社区版，创建平台和 Agent 的数据库与角色、运行 Django 迁移并初始化私有开发桶。用 `docker compose exec api python apps/backend/manage.py createsuperuser` 创建 Admin 账号。Agent 和 FFmpeg 服务通过 Compose 内网访问。

React 工作台用 Django 账号登录，提供项目列表与创建、任务树与进度、暂停继续、重试和素材库，公开 API 见 [T05 工作台 API 接入](docs/workbench-api.md)。Agent 的管理、运行、模型配置和恢复见 [T07 Agent 服务接入](docs/agent-service-api.md)。根目录 Compose 启动平台原生服务，创建原生项目所需的模型和 Agent 绑定见[生产后端接入](docs/production-integration.md)。仍需执行旧 n8n 任务的项目使用[旧工作流兼容配置](workflows/n8n/README.md)。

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
pnpm test:e2e
```

Playwright 访问运行中的工作台和真实 Django API。浏览器测试通过 `docker compose exec api python apps/backend/manage.py shell` 运行 `apps/web/e2e/fixture.py`，创建测试账号 `e2e-director`，并代替固定样例 n8n 工作流回传两集四镜的样例结果，素材经 T04 上传授权写入私有存储。不使用 Compose 时设置 `STUDIO_FIXTURE_SHELL=local`，改用本机 uv 环境运行。如果只启动了 PostgreSQL，先在一个终端从仓库根目录运行 `uv run --locked python apps/backend/manage.py runserver`，再在另一终端进入 `apps/web` 运行 `pnpm dev`。本地数据库设置默认连接 Compose 的 `studio` 库。如修改了开发密码，请在本机后端或 pytest 进程中设置对应的 `STUDIO_DB_PASSWORD`。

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
