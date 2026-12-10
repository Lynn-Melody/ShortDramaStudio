# n8n 开发目录

旧项目和工作流联调显式加载 `compose.legacy-n8n.yaml`。在仓库根目录运行 `docker compose -f compose.yaml -f compose.legacy-n8n.yaml up -d --wait`，编辑器地址为 `http://127.0.0.1:5678`。开发环境可沿用默认 `N8N_DB_PASSWORD=n8n-local` 和 `N8N_ENCRYPTION_KEY=local-n8n-development-key`，旧数据卷使用原有的数据库密码和加密密钥。Worker 的 `STUDIO_N8N_WEBHOOKS` 与 `STUDIO_N8N_DISPATCH_TOKEN` 也由此配置传入。

兼容配置将本目录只读挂载到 n8n 容器的 `/workflows`。初始化账号后，可以用界面的文件导入功能，或运行 `docker compose -f compose.yaml -f compose.legacy-n8n.yaml exec n8n n8n import:workflow --input=/workflows/<文件名>.json`。旧项目执行收尾后，同样用这两个配置文件运行 `docker compose -f compose.yaml -f compose.legacy-n8n.yaml stop n8n`，保留数据库和数据卷。

工作流容器可通过 `http://api:8000`、`http://agents:8010` 和 `http://render:8020` 访问相应服务。平台派发和回调见[工作流接入](../../docs/workflow-integration.md)。

## 全剧规划联调

1. 从 `.env.example` 准备 `.env`。设置独立的 `STUDIO_WORKFLOW_SERVICE_TOKEN`、`STUDIO_WORKFLOW_VERIFIER_TOKEN` 和 `STUDIO_N8N_DISPATCH_TOKEN`。启动 Compose 并在 n8n 编辑器中初始化账号。
2. 导入 [t03-series-plan-smoke.json](t03-series-plan-smoke.json)。创建两个 Header Auth 凭据。给 Dispatch 节点绑定 `X-Studio-Dispatch-Token`，其值为 Worker 的派发机密。给 Accept 和 Submit Result 节点绑定 `Authorization`，其值为 `Bearer <STUDIO_WORKFLOW_SERVICE_TOKEN>`。保存并发布工作流。 [n8n Webhook 官方文档](https://docs.n8n.io/integrations/builtin/core-nodes/n8n-nodes-base.webhook/)
3. 在 `.env` 中设置 `STUDIO_N8N_WEBHOOKS='{"series_plan":"http://n8n:5678/webhook/t03-series-plan-smoke"}'`，运行 `docker compose -f compose.yaml -f compose.legacy-n8n.yaml up -d worker` 使配置生效。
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

在「Agent configuration」节点填入已启动的 `writer`、`reviewer` 和 `artDirector` 的 UUID。全剧审核使用 `series-plan-review-v2`，分集审核使用 `episode-script-review-v3`。导入新版工作流前先更新岗位注册。同一执行中，编剧和审核使用独立会话。改稿按轮次读取编剧原稿，复审保留原审核轮次。`PASS` 直接采用编剧稿，可选建议记录在会话中。`REVISE` 触发一次定向返工，改稿保留原稿或复审仍需返工时回传 `script_review_limit`。`REJECT` 回传 `script_review_rejected`。美术接到的是最终采用稿。

接单响应只有 `accepted` 会进入生产。Agent 调用前检查平台活动状态，保留 Worker 派发中的原始截止时间，由 Agent 平台授权校验。已经接单的 Agent 轮询至终态或截止时间。网络或外呼状态不明时由平台超时处理，并按 [调用与核查](../../docs/agent-service-api.md#调用与核查)保留证据。请使用工作台重试入口进行新的执行。

### 固定模型联调

1. 在仓库根目录新建 git 忽略的目录 `.cache/t08`。运行 `python workflows/n8n/t08/generate.py --fixed-env .cache/t08/registry.env`。生成的文件提供 `STUDIO_AGENT_MODELS` 和 `STUDIO_AGENT_ROLES`。下列旧版导入使用 `t08-artDirector`。原生视觉规划样例使用 `t08-artDirectorV2`，包含结构化角色档案。
2. 在 Compose 使用的 `.env` 设置上述三个凭据及独立的 `STUDIO_WORKFLOW_VERIFIER_TOKEN`、`STUDIO_AGENT_VERIFIER_TOKEN`。设置 `STUDIO_N8N_WEBHOOKS='{"series_plan":"http://n8n:5678/webhook/t08-series-plan"}'`。运行 `docker compose -f compose.yaml -f compose.legacy-n8n.yaml --env-file .env --env-file .cache/t08/registry.env up -d`。
3. 在工作台创建并启动对应的固定 Agent，或创建测试账号 `t08-smoke`，将其密码放进当前终端的 `T08_WORKBENCH_PASSWORD`，运行 `python workflows/n8n/t08/verify_fixed.py --configure .cache/t08/series-plan.json`。这会通过公开 API 创建三名固定 Agent，将仓库的编剧、审核、美术总监提示词和场记技能装入配置，并生成包含 Agent UUID 的本地导入文件。
4. 在 n8n 导入、绑定凭据并发布。执行下列命令用工作台公开 API 创建项目、核对任务推进和三个 Agent 轮次。通过 `--webhook` 启用重放检查时，将派发凭据放进当前终端的 `STUDIO_N8N_DISPATCH_TOKEN`。

```powershell
python workflows/n8n/t08/verify_fixed.py --smoke completed --webhook http://127.0.0.1:5678/webhook/t08-series-plan
```

预期回传剧名 `Night Service`、第 1 集 `Last Train` 的大纲，并创建 `global_assets`。重放返回 `already_processed`，每个岗位仍只保留原执行的一条轮次。固定模型覆盖数据形状和流程，实际提示词与技能质量用真实模型输出评估。


## T08 完整链路样例

| 工作流键 | 导入文件 | Agent 步骤 |
| --- | --- | --- |
| `series_plan` | [全剧规划](t08-series-plan.json) | 编剧、审核、美术总监 |
| `episode_script` | [分集剧本](t08-episode-script.json) | 编剧、审核 |
| `episode_breakdown` | [分集结构化](t08-episode-breakdown.json) | 导演 |
| `visual_asset` | [关键视觉素材](t08-visual-asset.json) | 图片制作 |
| `shot_image` | [分镜图](t08-shot-image.json) | 分镜导演、图片制作 |
| `shot_audio` | [分镜音频](t08-shot-audio.json) | 声音导演。空音效直接回传 |
| `shot_video` | [分镜视频](t08-shot-video.json) | 分镜导演、视频制作 |
| `episode_edit` | [分集剪辑联调](t08-episode-edit.json) | 后期剪辑，输出样例交付 |

分集剧本使用第 2 版编审岗位契约。初稿和改稿都交付正文及下集承接要点，审核对照相应稿件核对要点。部署时先更新平台，再生成岗位注册文件并重启 Agent 服务，最后导入和发布新版分集剧本工作流。注册文件也保留第 1 版分集岗位契约供已在运行的工作流使用。

已绑定分集编审 Agent 的新项目也可由平台原生执行分集剧本。岗位注册文件由两条路径共用。配置见[平台原生分集剧本](../../docs/production-integration.md#平台原生分集剧本)。

已绑定导演 Agent 的新项目可由平台原生执行结构化，同样使用 `episode-breakdown-v2`。配置见[平台原生分集剧本结构化](../../docs/production-integration.md#平台原生分集剧本结构化)。

1. 使用上节的工作流和 Agent 凭据。为媒体工具另建 Header Auth 凭据 `T08 media tool`，头名为 `Authorization`，值为 `Bearer <T08_MEDIA_TOKEN>`。给本地媒体工具使用单独的随机测试值。
2. 生成两集四镜固定模型注册文件，设置八条 Webhook 映射，再启动 Compose。示例以 `studio-t08` 为 Compose 项目名；使用别的名称时同步修改媒体容器所加入的网络。

```powershell
New-Item -ItemType Directory -Force .cache/t08 | Out-Null
python workflows/n8n/t08/generate.py --case full --fixed-env .cache/t08/registry.env
$mapping = @{}
foreach ($key in 'series_plan','episode_script','episode_breakdown','visual_asset','shot_image','shot_audio','shot_video','episode_edit') {
    $mapping[$key] = "http://n8n:5678/webhook/t08-$($key.Replace('_','-'))"
}
$env:STUDIO_N8N_WEBHOOKS = ConvertTo-Json $mapping -Compress
docker compose -f compose.yaml -f compose.legacy-n8n.yaml -p studio-t08 --env-file .env --env-file .cache/t08/registry.env up -d --wait
```

3. 在同一 Compose 网络中启动只供联调的媒体工具。镜像使用仓库现有的渲染开发镜像及其 FFmpeg。环境中的 `T08_MEDIA_TOKEN` 与 n8n 对应凭据一致。

```powershell
$fixture = (Resolve-Path workflows/n8n/t08).Path
docker run -d --name studio-t08-media --network studio-t08_default --network-alias t08-media -e T08_MEDIA_TOKEN --mount "type=bind,source=$fixture,target=/fixture,readonly" --mount "type=volume,source=studio-t08_fixture,target=/jobs" --entrypoint python short-drama-studio-render:dev /fixture/media_fixture.py
```

4. 用上节的工作台账号和密码，生成含相应 Agent UUID 的八条本地导入文件。将生成文件导入 n8n、绑定四个凭据并发布。

```powershell
python workflows/n8n/t08/verify_fixed.py --configure-all .cache/t08/imports
python workflows/n8n/t08/verify_fixed.py --full
```

两个分集各有两个镜头，第二镜续拍第一镜。第一镜有对白和音效，第二镜没有。验证程序等待项目完成，并经工作台公开 API 检查每集两镜且已交付。联调工具产出可读的 PNG、静音 WAV、样例 MP4、VTT 和 JSON 时间轴，覆盖私有上传、采用版本、实际抽帧和任务推进。真实成片、配音和 T09 渲染由生产工具接入。为真实模型生成岗位注册文件时使用 `python workflows/n8n/t08/generate.py --roles-env .cache/t08/roles.env`，再按 [Agent 服务接入](../../docs/agent-service-api.md#模型和岗位配置)提供生产模型配置。

验证平台原生分镜图时，在工作台创建并启用使用 `t08-shotImageDirector` 固定模型的分镜导演，再以该实例绑定新项目。沿用关键素材阶段的 `t08-imageReviewer` 和图片工具。配置见 [平台原生分镜图制作](../../docs/production-integration.md#平台原生分镜图制作)。

### 媒体工具与私有上传

`Generate media` 将当前执行身份、可信截止时间、固定输入和 Agent 方案发给配置的媒体工具 `POST /generate`，`Idempotency-Key` 使用执行 ID。工具必须为同一键与输入保留同一作业和产物，返回 `{jobId, files:[{slot, contentType, sizeBytes, durationMs?}]}`。时长取实际产物。处理完成后报告作业 ID；工作流用平台接口登记该 ID，再按固定输入验证产物和申请上传。

- 关键素材、分镜图和分镜视频使用 `main`；对白、音效分别按输入顺序使用 `line-1`、`sound-1` 及后续编号。分集交付使用 `video`、`subtitles`、`timeline`。
- 续拍视频请求的 `continuation` 固定源视频版本和排他剪辑出点 `outMs`，`sourceRead` 是平台签发的短期读取授权。工具应在出点前解码最后一帧，用该图实际生成后镜，额外返回 `handoff` PNG 槽位和 `{frameMs, outMs}`。同一执行刷新的签名 URL 不改变作业的幂等输入。剪辑时间轴按后镜的 `handoff.outMs` 裁切上一镜，并据此累计后镜和字幕的时间偏移。
- `POST /upload` 接收 `{jobId, grants}`，每项授权包含槽位、平台签名地址和写入所需请求头。工具按 [素材接入约定](../../docs/media-integration.md#上传私有对象)写入同一份字节。成功后工作流才提交包含 `uploadId` 的生产回传。
- 工具调用状态不明时，工作流保留当前执行，由核查方在确认 n8n 停止后按执行 ID 查询工具作业，并结合平台和 Agent 记录完成核查。联调工具的作业目录以执行 ID 命名，可用于核对该次生成的清单。
- 平台目前给续拍媒体工具签发固定源视频的读授权。其他生产工具仍需接入各自所需的固定素材读取、媒体供应商与 T09 真实时间轴渲染。

续拍部署时，先更新平台、媒体工具和 Agent 岗位注册。待旧工作流执行收尾，再发布分镜视频工作流和剪辑工具，最后发布使用 `episode-breakdown-v2` 的结构化工作流。已固定的旧分镜快照能继续按原规则执行。

### 本地检查

```powershell
python workflows/n8n/t08/generate.py --check
node --test workflows/n8n/t08/series_plan.test.mjs
```

节点逻辑测试覆盖定向返工、更换步骤键并保留原轮次、可选建议后的原稿采用、复审上限、Agent 失败、待核查运行超时以及重复派发。另可在 Compose 用 `--case invalid` 生成固定注册文件，重建 `agents`，并运行 `python workflows/n8n/t08/verify_fixed.py --smoke failed`，验证 Schema 拒绝后的实际失败回传。
