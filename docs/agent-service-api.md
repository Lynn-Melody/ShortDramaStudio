# T07 Agent 服务接入

工作台调用平台的 `/api/v1`。运行调用方与核查方连接 Agent 服务的内网入口，平台执行权限由独立凭据授予。接口分别见 [公开契约](../contracts/public.yaml)、[Agent 运行契约](../contracts/agent-runtime.yaml)、[平台内部契约](../contracts/internal.yaml)和 [调用样例](../contracts/agent-v1.examples.json)。

## 工作台管理

| 方法和资源 | 返回 |
| --- | --- |
| GET `/agent-models` | `{ items }`，每个模型含 `id` 和 `name` |
| GET、POST `/agents` | 分页列表或新建详情（201，初始 `stopped`） |
| GET、PATCH、DELETE `/agents/{agentId}` | 详情、更新后详情或 204 |
| POST `/agents/{agentId}/start`、`/stop` | 状态更新后的详情，重复操作幂等 |
| GET、POST `/skills` | 分页列表或新建详情（201） |
| GET、PATCH、DELETE `/skills/{skillId}` | 详情、更新后详情或 204 |
| GET `/agents/{agentId}/sessions` | 按最近活动和 ID 倒序分页 |
| GET `/agents/{agentId}/sessions/{sessionId}/turns` | 成功接单后的只读轮次和状态 |

写操作使用工作台会话和 `X-CSRFToken`。PATCH 请求分别携带最新 `configVersion` 或 `version`。传入 `skillIds` 会完整替换有序挂载列表。400 返回字段错误。409 返回 `{ detail, code }`，管理冲突的 code 包含 `stale_version`、`skill_mounted`、`agent_started` 和 `agent_busy`。服务暂时不可用返回 503。

分页列表返回 `{ items, nextCursor }`，游标绑定到资源。轮次总是按升序返回，默认取最新一页，使用 `cursor` 装载更早一页，用 `afterTurn` 读取新轮次，或用 `fromTurn` 同时刷新某轮及其后续轮次。增量查询有后续页时 `hasMoreAfter` 为 true，用最后一个轮次号继续查询。排队、运行和待核查均映射为会话的 `processing`。Agent 列表和技能库按创建时间倒序。

## 调用与核查

1. 运行调用方使用 `STUDIO_AGENT_RUN_TOKEN` 向 Agent 服务 POST `/internal/v1/agent-runs`。请求给出平台执行身份、可信截止时间、岗位、步骤键、Agent ID 和提示词。可附已固定的素材版本引用和必须保留原文的旧轮次号。未指定会话名时总是新建。相同 `executionId + stepKey` 和规范化内容返回同一轮。首次接单返回 202，重放返回 200，内容冲突返回 409，已删除历史在原截止时间后七天内返回 410。
2. 运行调用方使用相同凭据 GET `/internal/v1/agent-runs/{runId}`，查询参数带 `projectId`、`taskId`、`schemaVersion`。运行状态为 `queued`、`running`、`reconciling`、`succeeded`、`failed` 或 `expired`。成功时 `result.data` 符合 `result.schemaVersion` 指定的岗位输出契约。调用方按自身业务规则采用结果。改稿使用新步骤键，可在同一会话中明确指定必须保留的 `preserveTurns`。
3. Agent 服务使用 `STUDIO_AGENT_PLATFORM_TOKEN` GET 平台的 `agent-context`，接单时核对固定引用，在轮询前复查执行。新模型提交前 POST 同一接口，平台验证执行并在同一事务登记潜在的外部请求。登记后即使工作流报错时作业 ID 尚未知，平台也会等待核查后再试。平台 `agent-input-reads` 给仍有效的执行签发固定版本的内网只读 URL，过期时间受执行限制。首批模型适配器使用纯文本、输入快照和版本引用。供应商作业有 ID 后先写入 Agent 库，然后按 `agent:{attemptId}` 向平台补登，包含当前执行过期或失败后仍待核查期间的补报。
4. 核查方使用独立的 `STUDIO_AGENT_VERIFIER_TOKEN` 向 Agent 服务 POST `/internal/v1/agent-executions/{executionId}` 冻结新外呼。GET 同一路径读取租约、请求、作业及登记证据。已冻结且没有活跃租约时，核查方取得供应商证据后可 POST 同一资源下的 `attempts/{attemptId}/resolve`。必须有证据证明发送进程已停止，或供应商已封闭幂等键并保证迟到请求无法接单，才能确认 `submissionClosed: true`。无作业时提交 `no_job`，作业已登记且结束时提交 `job_inactive` 和 `jobId`。登记冲突或同一外呼得到不同作业 ID 时，核实全部已知作业结束后提交 `registration_conflict` 和完整 `jobIds`。矛盾的迟到证据会重新打开核查。执行的 `requestsSettled` 只代表 Agent 侧证据。向平台提交既有 `provider-check` 确认前，核查方还需拿到 n8n 停止及请求处置证据，核实平台待核查的所有供应商作业。工作流离开执行前须等待已接收的 Agent 运行结束。失败分支若需提前退出，应先冻结 Agent 并核对请求和登记证据，再提交可能触发重试的失败回调。

## 模型和岗位配置

导演的 `episode-breakdown-v2` 和 `episode-breakdown-v3` 由代码发布岗位提示词，以采用剧本为准拆镜，并在接单快照记录 `productionPromptVersion`。新建原生项目为同一分集拆镜任务复用会话。重试时，若最近历史原文与固定剧本合计超出预算，历史镜头稿可进入摘要，显式指定的原文继续保留。已创建项目及兼容工作流按原会话地址派发。分集 v3 使用已采用的角色档案和固定 `characterId`。分集 v4 同时读取 `fixedInput.scriptParagraphs` 中的剧本段落编号和原文，每镜返回有序的 `sourceParagraphs`。

生产编剧的全剧规划和分集编剧步骤内置公共生产规则、编剧规则和步骤指令。使用原有编剧 Agent 绑定、启停和模型配置，接单快照固定实际系统提示词及其发布版本。登记为生产编剧的步骤使用发布规则，管理端的自由提示词和挂载技能适用于其余兼容步骤。分集 v2 沿用随稿交付的承接要点。岗位输出契约和已接单的运行快照继续有效。

编剧改稿沿用初稿会话。新版 n8n 工作流用 `draftTurn` 标出初稿轮次，以 `preserveTurns` 保留完整原文，改稿请求只携带指令、轮次和审核意见。审核和复审继续使用同一审核会话。

剧本审核的发布步骤为 `series-plan-review-v2` 和 `episode-script-review-v3`。部署时用 T08 的 `generate.py --roles-env` 刷新岗位注册，再启用新版工作流。旧工作流仍可使用原审核契约。新版使用固定的审核提示词，每条意见包含位置、问题描述、严重程度、修改前原文、实际影响、修改建议、验收条件和局部改后示例。审核输出只允许意见字段，详见[审核结果契约](../contracts/script-review-v2.schema.json)。

`PASS` 直接采用编剧稿，可附不触发返工的建议。`REVISE` 允许一次定向改稿，由同一审核会话复核。新版复审请求携带完整改稿及 `reviewTurn`，并由 `preserveTurns` 保留初审轮次中的原稿和意见。`REJECT` 表示需要上游决定，以 `script_review_rejected` 阻塞。复审继续要求返工时以 `script_review_limit` 阻塞。只有编剧的初稿或完整改稿可被采用。

关键素材审核使用 `image_reviewer/global-image-review-v1`。启用提示词审核的新执行改用 `global-image-review-v2`，每条意见增加必填的 `criterion`。分镜图审核使用 `image_reviewer/shot-image-review-v1`。Agent 在接单时固定当前候选的上传 ID，通过 `agent-input-reads` 申请限时只读 URL 并读取该候选字节。该接口分别用 `uploadId` 读取当前原生图片执行的候选，用 `versionId` 读取执行已固定的参考版本，请求提供其中一个。

启用专业图片制作时，`image_producer/image-production-check-v1` 使用代码内系统提示词和每个制作任务独立的会话。只有任务绑定的图片制作 Agent 可以在候选就绪后执行此检查，按实际候选、固定参考及可读取的分视图原图交付一致性发现。正式采用由独立的图片审核岗位依据同一候选决定。

候选图就绪后，平台在 `agent-context` 的 `fixedInput.imageReviewViews` 中给出本轮候选视图及 `all`。Agent 接单时将该集合纳入输出 Schema，并用同一份快照向模型提供要求和校验结果。审核意见的 `view` 必须在该集合中，后续返工只使用校验通过的结果。关键素材的候选由多个视图拼成时，`fixedInput.imageReviewViewUploads` 按拼版顺序列出各视图原图的 `view` 和 `uploadId`，平台允许为这些上传签发同样的只读授权。Agent 先读取候选和固定参考版本，再在剩余字节额度内依次附上这些原图，额度不足的原图跳过，不会使运行失败。缺少此字段的旧平台仍按注册的岗位 Schema 校验。

新版原生视觉规划使用 `art_director/series-plan-art-v2`，每项目一个会话。关键素材提示词使用 `art_director/art-asset-prompt-v1`，每项固定设计任务一个会话。两步的接单快照记录代码内系统提示词及 `productionPromptVersion`，使用既有轮次保留和自动压缩。历史关键素材提示词继续使用 `image_producer/asset-prompt-v1`。新执行的独立审核使用 `image_prompt_reviewer/asset-prompt-review-v2`，返工意见必须引用当前稿中该视图的原文。平台验证引用后将意见发回同一执行的编写会话，复审续用同一执行的审核会话。编写和审核各有自己的会话。新版返工通过 `preserveTurns` 保留 `previousDraftTurn` 或 `approvedDraftTurn`，并在本轮正文给出新增意见。侧面和背面返回 `baseView: "front"`，场景反向返回 `"overview"`，其余返回 `"none"`。主视角可从固定 `designReferences` 选择一个 `referenceVersionId`，实际图片由 Worker 读取并附给生成请求。已开始的旧执行沿用原岗位版本和会话方式。启用提示词审核的成图任务在 `fixedInput.imageReviewChecks` 中接收已批准的逐视图验收项。 成图审核 v2 同时在 `fixedInput.imageReviewPrompts` 中接收已批准的逐视图提示词，用于核对画风。

新版分镜导演以 `storyboard_director/shot-design-v1` 交付构图、表演、`prompt`、`references`、`videoPrompt` 和 `continuityIn/Out`。平台通过 `fixedInput.shotDesignContext` 提供镜头身份、采用的段落、可用素材规格以及相邻镜头。同一项目的同集同镜使用稳定会话名。初稿步骤 `shot-design.0`，首帧定向返工使用 `shot-design.1`，通过 `preserveTurns` 保留被审核稿。新版岗位使用代码发布的公共规则和提示词，接单时固定 `productionPromptVersion`，超预算时压缩可摘要的历史并保留指定原文。旧版 `shot-composition-v2` 仍可接单。

专业视频制作使用 `video_producer/video-production-plan-v1` 与 `video_producer/video-production-check-v1`。在模型注册中声明 `capabilities=["text","image","video"]`，网关须能理解视频的画面和音轨。每次提供实际首帧或交接帧和可选尾帧，依次放入 `input.inputImages`。自检另附 `input.inputVideo`，其结构为 `{uploadId, contentType: "video/mp4", base64}`，仅授权读取当前候选的带声预览。系统提示词由代码发布。制作阶段交付 `produce` 与执行指令，自检交付 `pass` 或带证据和修正指令的 `repair`，两阶段均可交付带责任岗位和证据的 `block`。

视觉模型注册的 `capabilities` 为 `["text", "image"]`。支持视觉的 HTTP 网关接收 `input.inputImages`，数组按候选图、已有参考图的顺序传递 `{uploadId 或 versionId, contentType, base64}`。数据仅用于模型请求，签名 URL 和图像字节不进入会话快照。

部署注册 `STUDIO_AGENT_MODELS` 和 `STUDIO_AGENT_ROLES` 两个 JSON 对象。默认两者均为空。无默认 Agent。模型按 ID 配置 `name`、`adapter`、`provider` 和 `pool`，可设 `model`、`parallelism`（默认 1）、`contextLimit`、`outputLimit`、`timeoutSeconds`。同供应商账号和模型池的模型须使用同一 `provider/pool` 和并发数。Agent Worker 按数据库中的池和项目轮转，未知调用保留并发名额，待查清后释放。

`fixed` 适配器使用对象类型的 `response` 回放固定结果，用于开发验收。上下文装配按序使用接单时的配置、技能正文、平台固定输入和历史。模型上下文以序列化 UTF-8 字节数保守计算，预留模型输出额度。摘要保存分类及来源轮次，保留最近轮次和显式固定的历史原文。完整历史仍可分页读取。

`http` 适配器调用已部署的文本模型网关。模型配置中的 `connection` 是环境变量名前缀，Worker 从 `<PREFIX>_URL` 和 `<PREFIX>_TOKEN` 解析地址和凭据。Compose 可通过 git 忽略的 `infra/agent-provider.env` 只向 Worker 注入这些变量。

| 网关调用 | 约定 |
| --- | --- |
| POST `/requests` | `Idempotency-Key` 请求头是持久化 UUID，JSON 为 `{ model, phase, input, maxOutputTokens }`，phase 为 `summary` 或 `answer` |
| GET `/requests/{key}` | 从同一幂等键读取已存在的供应商证据。会返回 `pending` 的异步网关须配置 `lookup: true` |
| 200、201 或 202 | 提供 `status` 及可用的 `jobId`、`result`、`usage`。status 为 `pending`（需要 jobId）、`completed`（结构化 result）或带确切拒绝证据的 `rejected` |

网络超时、不明确的状态和无法核实的调用进入待核查。租约接管使用查询或人工核查而避免重复提交。Worker 按当前供应商关联键记录迟到证据。结构化结果使用已接单的 JSON Schema 校验。岗位配置以 `{ "<role>": { "<stepVersion>": { ...JSON Schema... } } }` 提供，由 T08 定义各步骤的真实契约。支持 `screenwriter`、`script_reviewer`、`art_director`、`director`、`storyboard_director`、`image_producer`、`video_producer`、`sound_director` 和 `postproduction_editor`。岗位输出 Schema 的引用须在同一文档内。

## 部署与恢复

Compose 先以 `agents-db-init` 为新旧本地卷按需创建独立的 `studio_agents` 数据库和登录角色，再执行 `agents-migrate`，随后启动 `agents` 与 `agents-worker`。生产环境预先用运维身份创建独立数据库并限制网络访问。HTTP 与 Worker 使用普通运行角色，共享该库。生产配置应给工作台网关、平台执行授权、运行调用和核查分别设置不同的服务凭据。备份 Agent 数据库和部署的模型、岗位注册配置，恢复时先迁移数据库，再启动服务。Worker 重新领取过期租约并继续登记已知作业。模型网关凭据由部署环境提供。

开发验证命令见 [本地安装与验证](../README.md#本地安装与验证)。
