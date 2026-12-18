# Agent 服务接入

## 工作台管理

管理 API 使用 Django 会话，写入需 CSRF。平台网关使用独立的 `STUDIO_AGENT_MANAGEMENT_TOKEN` 访问 Agent 服务。详见[公开契约](../contracts/public.yaml)、[运行契约](../contracts/agent-runtime.yaml)和[接入样例](../contracts/agent-v1.examples.json)。

| 操作 | 路径与行为 |
| --- | --- |
| 岗位列表与详情 | GET `/api/v1/agents`、`/api/v1/agents/{agentId}`。`role` 为不可变岗位标识，`description` 为职责，`implemented` 表示完整生产能力是否已交付 |
| 模型 | GET `/api/v1/agent-models`。PATCH `/api/v1/agents/{agentId}` 仅接受 `{"modelId":"model-key","configVersion":1}`。版本冲突时重新读取 |
| 启停 | POST `/api/v1/agents/{agentId}/start` 或 `/stop`。启动时校验模型能力 |
| 会话 | GET `/api/v1/agents/{agentId}/sessions` 和其下的 `/{sessionId}/turns`。`cursor` 读取较早记录，`afterTurn` 和 `fromTurn` 读取新增、更新轮次，三者互斥 |

七个生产岗位为编剧、剧本审核、美术总监、导演、分镜导演、图片制作与视频制作。配音音效未实现，不能启动。质量审核尚未实现成片质检，可配置视觉模型并启用内部的 `image_prompt_reviewer` 与 `image_reviewer`。两个职责共用 `quality_reviewer` 的模型配置，使用不同会话。执行岗位、步骤契约与请求中的 Agent ID 必须匹配。

## 调用与核查

1. 运行调用方使用 `STUDIO_AGENT_RUN_TOKEN` 向 Agent 服务 POST `/internal/v1/agent-runs`。请求给出平台执行身份、可信截止时间、岗位、步骤键、Agent ID 和提示词。可附已固定的素材版本引用和必须保留原文的旧轮次号。必须指定 `sessionName` 和 `stepVersion`。相同 `executionId + stepKey` 和规范化内容返回同一轮。首次接单返回 202，重放返回 200，内容冲突返回 409，已删除历史在原截止时间后七天内返回 410。
2. 运行调用方使用相同凭据 GET `/internal/v1/agent-runs/{runId}`，查询参数带 `projectId`、`taskId`、`schemaVersion`。运行状态为 `queued`、`running`、`reconciling`、`succeeded`、`failed` 或 `expired`。成功时 `result.data` 符合 `result.schemaVersion` 指定的岗位输出契约。调用方按自身业务规则采用结果。改稿使用新步骤键，可在同一会话中明确指定必须保留的 `preserveTurns`。
3. Agent 服务使用 `STUDIO_AGENT_PLATFORM_TOKEN` GET 平台的 `agent-context`，接单时核对固定引用，在轮询前复查执行。新模型提交前 POST 同一接口，平台验证执行并在同一事务登记潜在的外部请求。登记后即使工作流报错时作业 ID 尚未知，平台也会等待核查后再试。平台 `agent-input-reads` 给仍有效的执行签发固定版本的内网只读 URL，过期时间受执行限制。供应商作业有 ID 后先写入 Agent 库，然后按 `agent:{attemptId}` 向平台补登，包含当前执行过期或失败后仍待核查期间的补报。
4. 核查方使用独立的 `STUDIO_AGENT_VERIFIER_TOKEN` 向 Agent 服务 POST `/internal/v1/agent-executions/{executionId}` 冻结新外呼。GET 同一路径读取租约、请求、作业及登记证据。已冻结且没有活跃租约时，核查方取得供应商证据后可 POST 同一资源下的 `attempts/{attemptId}/resolve`。必须有证据证明发送进程已停止，或供应商已封闭幂等键并保证迟到请求无法接单，才能确认 `submissionClosed: true`。无作业时提交 `no_job`，作业已登记且结束时提交 `job_inactive` 和 `jobId`。登记冲突或同一外呼得到不同作业 ID 时，核实全部已知作业结束后提交 `registration_conflict` 和完整 `jobIds`。矛盾的迟到证据会重新打开核查。执行的 `requestsSettled` 只代表 Agent 侧证据。 核查方还需确认平台 Worker 不再提交、在途请求均已查清、所有作业均已结束。使用独立 `STUDIO_WORKFLOW_VERIFIER_TOKEN` 读取平台 `GET /internal/v1/executions/{executionId}/provider-check`，核对完整作业快照后 POST 同一路径，提交执行身份、原样的 `jobs` 及全部三项确认。迟到登记会使旧快照失效。

## 模型和岗位配置

每个任务按岗位复用独立会话。编剧修改时保留原稿轮次，审核复核时保留原审核轮次。系统规则、岗位指令和各步骤输出契约随代码发布。导演按剧本段落拆镜，分镜导演使用固定版本参考和前后镜上下文。审核输出详见[审核结果契约](../contracts/script-review-v2.schema.json)。

专业视频制作使用 `video_producer/video-production-plan-v1` 与 `video_producer/video-production-check-v1`。默认要求 `capabilities=["text","image","video"]`，网关须能理解视频的画面和音轨。关闭[视频模型自检](production-integration.md#分镜带声直出)的项目只执行制作计划，可用 `["text","image"]`。每次提供实际首帧或交接帧和可选尾帧，依次放入 `input.inputImages`。自检另附 `input.inputVideo`，其结构为 `{uploadId, contentType: "video/mp4", base64}`，仅授权读取当前候选的带声预览。系统提示词由代码发布。制作阶段交付 `produce` 与执行指令，自检交付 `pass` 或带证据和修正指令的 `repair`，两阶段均可交付带责任岗位和证据的 `block`。

视觉模型注册的 `capabilities` 为 `["text", "image"]`。支持视觉的 HTTP 网关接收 `input.inputImages`，数组按候选图、已有参考图的顺序传递 `{uploadId 或 versionId, contentType, base64}`。数据仅用于模型请求，签名 URL 和图像字节不进入会话快照。

部署注册 `STUDIO_AGENT_MODELS`，默认空对象。模型按 ID 配置 `name`、`adapter`、`provider` 和 `pool`，可设 `model`、`parallelism`（默认 1）、`contextLimit`、`outputLimit`、`timeoutSeconds`。同供应商账号和模型池的模型须使用同一 `provider/pool` 和并发数。Agent Worker 按数据库中的池和项目轮转，未知调用保留并发名额，待查清后释放。

`fixed` 适配器使用对象类型的 `response` 回放固定结果，用于开发验收。上下文装配按序使用接单时的模型和系统规则、平台固定输入和历史。模型上下文以序列化 UTF-8 字节数保守计算，预留模型输出额度。摘要保存分类及来源轮次，保留最近轮次和显式固定的历史原文。完整历史仍可分页读取。

`http` 适配器调用已部署的文本模型网关。模型配置中的 `connection` 是环境变量名前缀，Worker 从 `<PREFIX>_URL` 和 `<PREFIX>_TOKEN` 解析地址和凭据。Compose 可通过 git 忽略的 `infra/agent-provider.env` 只向 Worker 注入这些变量。

| 网关调用 | 约定 |
| --- | --- |
| POST `/requests` | `Idempotency-Key` 请求头是持久化 UUID，JSON 为 `{ model, phase, input, maxOutputTokens }`，phase 为 `summary` 或 `answer` |
| GET `/requests/{key}` | 从同一幂等键读取已存在的供应商证据。会返回 `pending` 的异步网关须配置 `lookup: true` |
| 200、201 或 202 | 提供 `status` 及可用的 `jobId`、`result`、`usage`。status 为 `pending`（需要 jobId）、`completed`（结构化 result）或带确切拒绝证据的 `rejected` |

网络超时、不明确的状态和无法核实的调用进入待核查。租约接管使用查询或人工核查而避免重复提交。Worker 按当前供应商关联键记录迟到证据。结构化结果使用已接单的 JSON Schema 校验。

## 部署与恢复

Compose 先以 `agents-db-init` 为新旧本地卷按需创建独立的 `studio_agents` 数据库和登录角色，再执行 `agents-migrate`，随后启动 `agents` 与 `agents-worker`。生产环境预先用运维身份创建独立数据库并限制网络访问。HTTP 与 Worker 使用普通运行角色，共享该库。生产配置应给工作台网关、平台执行授权、运行调用和核查分别设置不同的服务凭据。备份 Agent 数据库和部署的模型配置，恢复时先迁移数据库，再启动服务。Worker 重新领取过期租约并继续登记已知作业。模型网关凭据由部署环境提供。

全新安装由合并迁移初始化九个岗位。旧库升级时先排空请求并核查未决尝试。迁移按当前名称或岗位标识映射，短剧编剧对应编剧，声音导演对应配音音效，后期剪辑对应质量审核。无法辨认、重复或有未决请求时中止。保留匹配岗位 ID、模型键和历史会话，后两个岗位默认停用，质量审核需重新核对视觉模型后启动。旧配置表随升级移入独立 `agent_position_archive` 归档，运行服务不查询归档。升级前备份数据库，回滚需恢复配套代码和备份。

### 输出校验与核查

先执行 Agent 迁移。非摘要尝试的原始结构化结果经凭据脱敏后保存在 Agent 库的 `raw_response`，可能仍含项目内容，按会话数据限制访问和备份。失败诊断只显示契约路径和约束。可确定的容器、整数格式及可选参考版本空值在本地处理。编剧、导演、美术和审核岗位的字段名拼错时，仅在该对象（含由判别字段确定的分支）的契约中恰有一个未使用、两者均不少于六个字符、前三个字母相同且至多相差两个字符的字段时改回，两名称（不计大小写）的差异部分若是 `Id`、`Ids` 或 `Ms`、`Sec`、驼峰 `S` 等单位，即增减或改变了标识或单位，则不改，以免秒被当成毫秒、位置编号被当成位置描述；仅大小写不同的同一单位仍可改回，再做完整校验。

`STUDIO_AGENT_FORMAT_REPAIR` 仅对 agents-worker 生效，默认 0。设置为 1、2、3 可允许每个运行增加至多相应次数的文字调用，单独记录作业和用量，可能计费。首版只对美术素材提示词中单条过长的 checks 请求按标点拆分。修正沿用原运行和模型，仅发送原答案、契约和错误说明，不重复发送历史、图片和素材。拆分后必须逐字拼回原文，其余字段不得变更。接单状态不明时只查询。缺失事实、错误 ID 和业务审核意见不由格式修正处理。

配置独立的 `STUDIO_AGENT_VERIFIER_TOKEN` 后可用以下命令预览。核查服务不需要模型凭据。

```sh
docker compose run --rm --no-deps agent-verifier python apps/backend/manage.py verify_agent_jobs --project PROJECT_UUID
docker compose --profile agent-verification up -d agent-verifier
```

第二条启用每分钟扫描并确认，可改用首条加 `--execution EXECUTION_UUID --apply` 单次执行。范围限于全剧故事、视觉规划、分集剧本、导演拆解的指定失败，以及尚未出图的全局素材首次提示词写作失败。服务核对检查点、冻结前后运行和供应商作业登记，确认后只解除核查。缺失证据、迟到冲突、在途请求、已涉及媒体生成的步骤保持人工核查。重试复用的轮次没有新的供应商作业，若该次执行的后续步骤再次失败，也需人工核查。业务审核明确拒绝时，不自动复用被拒的稿件。

对升级前未保存回包的格式失败，先核查并冻结执行，再按项目指定一个或多个 `--execution`。下面命令默认只预览，加 `--apply` 才会在全部通过后写入缺失的脱敏回包。网关必须支持按原键查询且已完成的作业 ID 相符。命令不会发起生成、覆盖旧结论或自动重试。

```sh
docker compose exec agents-worker python apps/agents/manage.py revalidate_agent_outputs --project PROJECT_UUID --execution EXECUTION_UUID
```

开发验证命令见 [本地安装与验证](../README.md#本地安装与验证)。
