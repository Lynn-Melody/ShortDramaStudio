# n8n 开发目录

将可导入的工作流 JSON 放在这里。Compose 将此目录只读挂载到 n8n 容器的 `/workflows`。在编辑器中完成本地账号初始化后，可以用界面的文件导入功能，或用 `docker compose exec n8n n8n import:workflow --input=/workflows/<文件名>.json` 导入。

工作流容器可通过 `http://api:8000`、`http://agents:8010` 和 `http://render:8020` 访问相应服务。平台派发和回调见[工作流接入](../../docs/workflow-integration.md)。

## 全剧规划联调

1. 从 `.env.example` 准备 `.env`。设置独立的 `STUDIO_WORKFLOW_SERVICE_TOKEN`、`STUDIO_WORKFLOW_VERIFIER_TOKEN` 和 `STUDIO_N8N_DISPATCH_TOKEN`。启动 Compose 并在 n8n 编辑器中初始化账号。
2. 导入 [t03-series-plan-smoke.json](t03-series-plan-smoke.json)。创建两个 Header Auth 凭据。给 Dispatch 节点绑定 `X-Studio-Dispatch-Token`，其值为 Worker 的派发机密。给 Accept 和 Submit Result 节点绑定 `Authorization`，其值为 `Bearer <STUDIO_WORKFLOW_SERVICE_TOKEN>`。保存并发布工作流。 [n8n Webhook 官方文档](https://docs.n8n.io/integrations/builtin/core-nodes/n8n-nodes-base.webhook/)
3. 在 `.env` 中设置 `STUDIO_N8N_WEBHOOKS='{"series_plan":"http://n8n:5678/webhook/t03-series-plan-smoke"}'`，运行 `docker compose up -d worker` 使配置生效。
4. 通过 Django shell 创建并启动项目。用返回的项目 ID 在 n8n 执行记录和 Django 数据库中核验，预期规划任务完成、项目名称为 `Night Service`、新增一集 `Last Train`，并创建 `global_assets` 任务。样例只提供全剧规划的 Webhook。

```powershell
docker compose exec api python apps/backend/manage.py shell -c "from production.services import create_project; from scheduler.worker import configured_scheduler; project, _ = create_project('A ghost train returns.'); configured_scheduler().set_enabled(project.pk, True); print(project.pk)"
```


## T08 全剧规划

导入 [t08-series-plan.json](t08-series-plan.json) 后，在画布上可以看到编剧初稿、初审、一次返工和复审、美术总监以及平台回传。生成源在 [t08](t08)。修改源后从仓库根目录运行：

```powershell
python workflows/n8n/t08/generate.py
python workflows/n8n/t08/generate.py --check
```

配置三个 n8n Header Auth 凭据，并在导入后按节点用途绑定：

| 用途 | 凭据名称 | 请求头 | 值 |
| --- | --- | --- | --- |
| Worker 派发 | T08 webhook dispatch | `X-Studio-Dispatch-Token` | `STUDIO_N8N_DISPATCH_TOKEN` |
| 平台接单、状态和回传 | T08 platform workflow | `Authorization` | `Bearer <STUDIO_WORKFLOW_SERVICE_TOKEN>` |
| Agent 接单和轮询 | T08 Agent run | `Authorization` | `Bearer <STUDIO_AGENT_RUN_TOKEN>` |

在「Agent configuration」节点填入已启动的 `writer`、`reviewer` 和 `artDirector` 的 UUID。工作流使用 `series-plan-draft-v1`、`series-plan-review-v1`、`series-plan-revision-v1` 和 `series-plan-art-v1` 的岗位契约，配置源见 [series_plan.py](t08/series_plan.py)。同一执行中，编剧和审核各使用自己的会话。改稿和复审使用新的步骤键，并保留各自的上一轮。仅有可选意见时，编剧可说明理由并保留初稿。有必改项却保留初稿，或复审仍有未处理意见时，回传 `script_review_limit`。美术接到的是最终采用稿。

接单响应只有 `accepted` 会进入生产。Agent 调用前检查平台活动状态，保留 Worker 派发中的原始截止时间，由 Agent 平台授权校验。已经接单的 Agent 轮询至终态或截止时间。网络或外呼状态不明时由平台超时处理，并按 [调用与核查](../../docs/agent-service-api.md#调用与核查)保留证据。请使用工作台重试入口进行新的执行。

### 固定模型联调

1. 在仓库根目录新建 git 忽略的目录 `.cache/t08`。运行 `python workflows/n8n/t08/generate.py --fixed-env .cache/t08/registry.env`。生成的文件提供 `STUDIO_AGENT_MODELS` 和 `STUDIO_AGENT_ROLES`。
2. 在 Compose 使用的 `.env` 设置上述三个凭据及独立的 `STUDIO_WORKFLOW_VERIFIER_TOKEN`、`STUDIO_AGENT_VERIFIER_TOKEN`。设置 `STUDIO_N8N_WEBHOOKS='{"series_plan":"http://n8n:5678/webhook/t08-series-plan"}'`。运行 `docker compose --env-file .env --env-file .cache/t08/registry.env up -d`。
3. 在工作台创建并启动对应的固定 Agent，或创建测试账号 `t08-smoke`，将其密码放进当前终端的 `T08_WORKBENCH_PASSWORD`，运行 `python workflows/n8n/t08/verify_fixed.py --configure .cache/t08/series-plan.json`。这会通过公开 API 创建三名固定 Agent，将仓库的编剧、审核、美术总监提示词和场记技能装入配置，并生成包含 Agent UUID 的本地导入文件。
4. 在 n8n 导入、绑定凭据并发布。执行下列命令用工作台公开 API 创建项目、核对任务推进和三个 Agent 轮次。通过 `--webhook` 启用重放检查时，将派发凭据放进当前终端的 `STUDIO_N8N_DISPATCH_TOKEN`。

```powershell
python workflows/n8n/t08/verify_fixed.py --smoke completed --webhook http://127.0.0.1:5678/webhook/t08-series-plan
```

预期回传剧名 `Night Service`、第 1 集 `Last Train` 的大纲，并创建 `global_assets`。重放返回 `already_processed`，每个岗位仍只保留原执行的一条轮次。固定模型覆盖数据形状和流程，实际提示词与技能质量用真实模型输出评估。
