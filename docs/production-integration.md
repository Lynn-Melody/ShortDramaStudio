# T02 生产后端接入

## 工作流接入（T03、T08）

HTTP 调用和本地 n8n 样例见[工作流接入](workflow-integration.md)。

使用 `configured_scheduler()` 加载注册表。Worker 通过 `WorkflowRequest` 提供 `name`、`schedule_id`、`task_id`、`task_type`、`definition_version`、`execution_id` 和 `deadline_at`。HTTP 层将 `schedule_id`、`definition_version` 分别映射为 `projectId`、`schemaVersion`。首次调用 `accept_workflow(execution_id)` 返回 `WorkflowAcceptance(status="accepted", payload=...)`，`payload` 是固定的业务输入。

`contracts.production_v1.LEAVES` 按任务类型提供工作流名、输入和成功结果的结构化数据校验器。`validate_leaf_input(task_type, value)` 校验输入，`validate_leaf_success(task_type, inputs, value)` 校验 `{"data": {...}, "outputs": [...]}` 及业务约束。样例覆盖所有叶子类型。[生产 v1 样例](../contracts/production-v1.examples.json)

| 工作流名 | 任务类型 |
| --- | --- |
| `series_plan` | `series_plan` |
| `episode_script` | `episode_script` |
| `episode_breakdown` | `episode_breakdown` |
| `visual_asset` | `character_asset`、`scene_asset`、`prop_asset` |
| `shot_image` | `shot_image` |
| `shot_audio` | `shot_dialogue`、`shot_sound` |
| `shot_video` | `shot_video` |
| `episode_edit` | `episode_edit`（第 1 版） |

`characters` 可随全剧规划返回并传入分集剧本。人物配置由 `name` 和 `profile` 组成。分集新增素材按 `episodeNumber` 标记范围，全剧素材省略该字段。分集结构化通过已有的 `assetKey` 引用可复用素材，`data.assets` 只声明项目中尚无的素材键。

分集剧本的采用结果将 `nextEpisodeHandoff` 和 `script` 一起保存在任务产出中。该集制作任务完成后，批次将该要点作为下一集剧本输入的 `previousEpisodeHandoff`，编剧与审核读取同一份固定输入。这两个字段最长 2000 字符。首集无此输入。上一集的旧版采用稿缺少要点，或明确没有待承接事项时，也省略此字段。

分轨流程中，无对白时分镜对话任务在本地直接完成。有对白时，配音按顺序提供逐句时长与时间戳。视频目标时长取分镜预计值与最后一句对白结束时间加 250 毫秒中的较大值，上限为 v1 支持的 24 小时。视频 `lipSync` 只含口型驱动配音，合成 `shots[].dialogue` 包含全部配音版本和时间戳。音效即使没有提示也会走 `shot_audio`，返回空的 `data.takes` 和 `outputs`。

回调使用 `scheduler.submit_workflow_result(execution_id, Completed(output), record_outputs=...)` 或 `Failed(...)`。`provider_busy` 表示供应商或服务暂时繁忙。生产叶子最多尝试三次，失败后分别退避 5 秒和 10 秒。需要核查供应商活动时，沿用 `confirm_provider_jobs_inactive`，由调度器在确认后安排重试。其他工作流错误码按原规则阻塞。

当前执行的成功包先由生产叶子校验，再进入同一个事务中的产物登记、生产数据写入、任务完成和进度更新。重复结果的状态为 `already_processed`。格式或业务校验失败后可按既有调度接口检查任务的 `blocked_reason`。

## 平台原生全剧规划

部署 API 时用 `STUDIO_SERIES_PLAN_AGENTS` 绑定三个已启用的 Agent。值是一个 JSON 对象，键为 `writer`、`reviewer`、`artDirector`，值为各自 Agent 的 UUID。配置该对象后，新项目使用第 2 版根任务与全剧规划，并固定当时的 Agent 绑定。空对象时，新项目仍使用第 1 版。既有项目继续按创建时的版本运行。

Worker 使用 `STUDIO_AGENT_SERVICE_URL` 和 `STUDIO_AGENT_RUN_TOKEN` 连接 Agent 服务。服务继续使用 [T08 注册的岗位契约](../workflows/n8n/README.md#t08-全剧规划)。故事定稿和视觉规划的 Agent 调用由平台 Worker 驱动。每轮提交或查询后，工作检查点记录 Agent 轮次编号和结果。同执行、同步骤键的传输重试沿用 Agent 服务的幂等接单。失败或超时使用既有供应商核查流程，核查平台执行和 Agent 服务的请求与作业证据。

新建原生项目固定使用 `art_director/series-plan-art-v2`，每个项目保留一个视觉规划会话。全剧视觉规范 `visualGuide` 包含画风、色彩、光影和提示词写法。`characterDesigns` 按 `characterId` 标识人物，`assets[].characterId` 把常服、制服等不同 `assetKey` 关联到同一人物。工作台项目详情在 `plan.characterDesigns` 返回已采用档案。历史项目保留原绑定、契约和执行会话。

平台检查视觉规范、角色档案的外观字段和素材描述。发现 Idea 未指定的色号、尺寸数值或审图说明、场景描述中的人物，或道具的多角度要求时，在同一会话以 `draftTurn` 和检查片段请求一次完整改稿。素材清单和角色身份须保持一致。

## 平台原生人物声线

配置原生全剧规划后，可在 API 进程启用 `STUDIO_CHARACTER_VOICES=1`，并在平台 Worker 配置国内版 `STUDIO_MINIMAX_API_KEY`。Compose 支持分别注入开关和凭据。项目创建时固定开关，改动开关后新建项目即可试用。 [MiniMax 接口密钥](https://platform.minimax.cn/console/keys)

全剧编剧为有台词的角色填写 `voiceDescription`。角色的 `name` 是采用记录中的标识，在同一全剧规划内保持唯一。Worker 调用国内版 MiniMax 音色设计接口，每轮以同一段台词生成两条 MP3，逐条存入私有对象存储，再一起发布候选。制片在任务的产出面板试听后采用一条，或退回本轮并用现有重试操作生成下一批。全局素材任务的 `voices` 记录角色名和确切的音频素材版本，历史音频版本可继续用作分镜带声直出的参考。 [MiniMax 音色设计接口](https://platform.minimax.cn/docs/api-reference/voice-design-design)

## 平台原生分镜带声直出

为新项目启用时，API 设置 `STUDIO_NATIVE_VIDEO_MODEL=doubao-seedance-2-5-260628`，并启用原生全剧规划和 `STUDIO_CHARACTER_VOICES=1`。Worker 设置 `STUDIO_SEEDANCE_API_KEY` 和试音服务凭据，并能运行 FFmpeg 和 FFprobe。Compose Worker 镜像内置两者。省略模型配置时，新项目走分轨流程。已创建项目及在途执行按各自快照运行。同一项目 UUID 的重放从原快照读取开关及模型。

Worker 使用火山方舟北京地域的 Seedance 2.5 标准版，以 `generate_audio=true` 提交任务。模型收到原分镜画面要求与全剧视觉规范、结构化对白与音效。新版单镜还附采用的运动提示词和承接约束。Worker 从项目私有存储内读取精确版本，把 PNG、JPEG 或 WebP 图片及 WAV 音色片段内联传入。图片需符合模型尺寸约束，宽和高为 300–6000 像素，宽高比为 0.4–2.5。续拍沿用同集上一镜的采用版视频与排他出点，由 FFmpeg 抽出并登记出点前的最后一帧，将该帧作为下一镜参考。请求的目标时长按预计时长向上取整，范围为 4–30 秒。含说话人的请求使用方舟全模态参考模式，在提示中指定首帧参考。无对白时使用专用首帧模式。 [创建视频生成任务](https://docs.volcengine.com/docs/ark/create-video-generation-task-api?lang=zh) · [Seedance 2.5 提示词指南](https://docs.volcengine.com/docs/ark/seedance-2-5-prompt-guide?lang=zh)

首轮只接收用全剧规划中固定角色名标注的说话人，含旁白和画外音。启用原生分集结构化时，Worker 在导演提示中列出固定名字。平台按对白中角色首次出现的顺序编号，每个角色只给一段参考。声线必须是该角色已经采用的确切试音版本。缺少映射将阻塞该镜。Worker 将选择版解码为单声道 WAV，去除开头静音后截取最多 3 秒，每段至少 2 秒，最多 10 段、总计不超过 30 秒。声音由模型按提示中的角色与音频编号匹配。音色一致性、对白完整度与全模态模式的首帧衔接效果需以真实样片验收。方舟限制直接提交含真人脸的参考图和视频。 [Seedance 2.5 能力与规格](https://docs.volcengine.com/docs/ark/seedance-2-5?lang=zh)

管理执行在发起请求前登记供应商请求意图，接单后立即登记 `seedance-video` 作业。Worker 重启后通过这一作业 ID 查询，状态为 queued 或 running 时继续同一执行，输出上传成功后可从原私有槽位恢复。接单结果不明确时进入供应商核查，禁止自动重复提交。查询失败、作业终态和文件校验失败通过既有工作台执行信息呈现。核查人需在方舟查询作业，确认前一执行的请求及作业均已停止，再以既有供应商核查接口确认和重试。Worker 只从 `STUDIO_SEEDANCE_RESULT_HOSTS` 所列域名及其子域下载 HTTPS 结果，默认 volces.com。下载不附 API 凭据。 [查询视频生成任务](https://docs.volcengine.com/docs/ark/get-video-generation-task-api?lang=zh)

完成时登记验证过视频轨、音轨和实测时长的原始 MP4。合成固定输入沿用 video 素材引用，使用 `nativeAudio.hasDialogue` 标记视频已含原声及是否有未定时对白，`dialogue` 和 `sound` 数组为空。剪辑工具应直接保留这一视频的音轨。上一镜 `nativeAudio.hasDialogue` 为 true 时，续拍必须使用整镜尾部。

#### 专业视频制作

API 可设置 `STUDIO_VIDEO_PRODUCTION='{"producer":"<视频制作 Agent UUID>"}'`。新项目需要启用原生分集拆镜、新版分镜设计、成图审核和带声直出，视频制作与分镜导演、图片制作和成图审核分别绑定。Agent 使用支持画面和声音的[视频输入模型](agent-service-api.md)。未绑定时仍可直接按分镜生成，省略制作指令和模型自检。

每个任务复用 `<taskId>/video` 会话。Agent 根据采用首帧或实际交接帧及可选尾帧给出执行指令。Worker 核验原始 MP4 的视频轨、音轨和时长，转出带声预览送同一会话自检。生成缺陷只允许一次返工，保留原参考、固定分镜和首轮执行要求，叠加本次修正指令，单独登记 `seedance-video-repair` 作业。上游问题保留证据与责任岗位，停止该镜。每轮提交前独立登记 `VideoSubmission`，接单状态未知时需核查。成功任务的 `videoProduction` 记录镜头 ID、参考、模型参数、提示词、各轮上传与作业 ID、自检及供应商返回的用量与成本，费用未知时为 `null`。仅通过自检的原片成为采用版。

#### 自动粗剪

新建带声直出项目固定 `nativeRoughCut=true`。所有分镜就绪后运行第 3 版 `episode_edit`。Worker 使用 FFmpeg 对齐首镜画布，等比缩放并补边，按采用版和续拍出点拼接，统一编码 H.264 与 48 kHz AAC。整集 MP4、按镜粗对齐的 WebVTT 和 `native-rough-cut-v1` JSON 时间轴使用原交付接口。时间轴的 `clips` 按镜号列出源版本、源时长、保留范围、节目起止毫秒、对白及交接帧。通过时间轴摘要校验已经上传的文件，恢复时补齐缺项。三项均验证成功后写入 `Episode.deliveries`。

原快照中没有粗剪开关的带声项目保留第 2 版占位流程，分轨项目使用第 1 版外部剪辑流程。

## 平台原生分集剧本

新启动的全剧和分集编审执行使用内置审核契约 `series-plan-review-v2` 和 `episode-script-review-v3`。在途执行从检查点沿用原审核契约。

部署 API 时设置 `STUDIO_EPISODE_SCRIPT_AGENTS`，用 JSON 对象的 `writer` 和 `reviewer` 键绑定两个已启用 Agent 的 UUID。此配置可独立于原生全剧规划启用。平台在创建项目时固定分集编审绑定。同一项目 UUID 的重放沿用原绑定，未绑定的项目继续使用 `episode_script` n8n 工作流。

Worker 沿用上述 Agent 服务 URL 和运行令牌。Agent 服务可通过 `python workflows/n8n/t08/generate.py --roles-env <path>` 注册 `episode-script-draft-v2`、`episode-script-review-v3` 和 `episode-script-revision-v2`。平台以既有 v1 Agent HTTP 协议提交这些岗位步骤，持久化步骤结果和运行编号。编剧改稿与审核复审各自续用原会话。新版审核返回 `PASS` 时直接采用，随附的可选意见供编剧参考。有必改项却保留初稿，或复审仍有待处理意见时，以 `script_review_limit` 阻塞该分集。通过时，正文及同一份稿件的承接要点一起采用。

## 平台原生分集剧本结构化

专业导演以采用剧本、视觉规范、素材清单和固定镜头时长上限为依据。整集按顺序交付镜头和确需补制的资产，保留对白原词、说话人及顺序；超限时在自然停顿或动作交接处拆镜。新版原生项目在一次分集拆镜任务内用同一个导演会话，重试沿用该会话，其他分集使用独立会话。创建时固定的会话方式随项目重放。新造型的身份和素材归属见下文的[关键素材提示词审核](#关键素材提示词审核)。

在 API 设置 `STUDIO_EPISODE_BREAKDOWN_AGENTS`，用 JSON 对象的 `director` 键绑定一个已启用的导演 Agent UUID。此配置可独立于原生全剧规划和分集编审启用。配置为空的项目走既有 `episode_breakdown` n8n 工作流。

用 `STUDIO_EPISODE_MAX_SHOT_DURATION_MS` 设置单镜预计时长上限，默认 8000，支持 1 至 8000 的整数。启用原生结构化后，项目创建时固定导演绑定和生效上限。Worker 用 v1 Agent HTTP 协议派发一次 `episode-breakdown-v2`，导演从固定输入的 `maxShotDurationMs` 读取上限。平台在写入分镜之前按同一值检查每镜的 `estimatedDurationMs`，等于上限可以通过，超限会阻塞任务。旧的固定输入没有上限字段时，仍按原有契约验证。

Agent 服务继续使用 T08 岗位注册文件。运行 ID、步骤和结果存入已有派发检查点。同一项目 UUID 的创建重放继续读取原绑定与上限，Worker 重启时使用固定输入和步骤键恢复原执行。

## 素材与交付登记（T04）

### 平台原生关键素材制作

配置原生全剧规划后，在 API 为新项目配置 `STUDIO_GLOBAL_IMAGE_REVIEWER`，值为一个已启用的图片审核 Agent UUID。项目创建时固定全局和分集关键素材的派发选择与 Agent 绑定，两处共用同一 Agent 和图片工具。此前只启用全局原生素材的项目保留原分集路线，同一项目 UUID 的创建重放沿用快照中的绑定。Agent 注册 `image_reviewer/global-image-review-v1` 岗位和支持 `["text", "image"]` 的模型。`python workflows/n8n/t08/generate.py --roles-env <path>` 可以导出岗位契约。

分集生成请求和候选审核输入均携带 `episodeNumber`，采用版本归属本集。导演用 `episode-breakdown-v2` 在新增场景中可选填写 `reverseViewPrompt`。本集只为新增素材键创建制作任务，复用的素材固定到已采用的 `versionId`。新增清单为空时，分集素材批次直接完成。

Worker 配置 `STUDIO_SEEDREAM_IMAGES=1` 后，原生关键素材和分镜首帧直接调用北京方舟的 `doubao-seedream-5-5-261028`。优先使用 `STUDIO_SEEDREAM_API_KEY`，留空时复用 `STUDIO_SEEDANCE_API_KEY`，共享 Key 需要同时授权对应的两个模型。每次传入一个视图的提示词和实际参考图，生成单张 JPEG 并写入平台私有对象存储。人物正、侧、背视图固定使用竖版 `1584x2816`，让全身人物和手部等细节占满画面；其他视图使用 `2K` 档，由模型按提示词决定画幅。分镜导演最多选择九张参考图，保留一次返工时传入上一版的能力。每个视图在提交前登记本地请求标识，已入库的结果可恢复；已登记且无入库结果时通过现有外部作业核查流程处理，避免自动重复提交。 [Seedream 5.5 接口](https://docs.volcengine.com/docs/ark/seedream-5-5?lang=zh)

Seedream 读取响应最多等待 90 秒，连接最多等待 5 秒，两者均受当前执行的剩余时间限制。等待期间持有当前执行锁，后续领取可从私有存储恢复已写入的视图。请求的 `X-Client-Request-Id` 使用本地登记的请求标识，可与已开启投递的方舟调用日志关联。

也可通过 `STUDIO_IMAGE_MEDIA_URL` 与 `STUDIO_IMAGE_MEDIA_TOKEN` 使用外部图片工具，复用 `POST /generate` 和 `POST /upload` 的媒体清单及签名上传接口。未启用 Seedream 时使用该工具，已登记作业的执行沿用其登记的提供方。外部工具按 `Idempotency-Key` 复用作业，键由执行 UUID 与 `viewStep` 生成。两种方式都由 Worker 校验实际文件、组装多视图并把同一候选交给审核和采用事务。

本地测试覆盖固定媒体工具与模拟 Seedream 响应。真实生成和画面质量由部署时配置的生图提供方和视觉网关验证。图片审核结果由 Agent 运行记录保留，Worker 在审核没有通过时不登记采用版本。

#### 专业图片制作

API 可设置 `STUDIO_IMAGE_PRODUCTION='{"agent":"<图片制作 Agent UUID>","frameSize":{"width":1080,"height":1920}}'`。新建项目固定该配置，需要已启用新版原生分镜和美术提示词审核。图片制作绑定需独立于美术总监、分镜导演和相应审核岗位，使用支持图片输入的 Agent 模型。生成 `--roles-env` 安装 `image_producer/image-production-check-v1` 角色契约。项目可省略 `frameSize` 来保留兼容视频制作的首帧源分辨率。指定尺寸须符合原生视频的首帧尺寸范围。尺寸不兼容的来源图会在审核前做必要的居中裁切和重采样，三视图和续拍交接帧由各自制作规则处理。

Seedream 由 Worker 直接调用。配置授权图片工具时，由该工具接入允许的 ComfyUI 工作流或图片模型。工具收到 `plan.production`，其中包括 `assetKey` 或 `shotId`、`workflowVersion` 及 `operation`（`generate` 或 `repair`）。修复请求的最后一张参考图是上一版待修候选。网关可在已有的 `/generate` 响应中附加 `production`，报告实际 `model`、`modelVersion`、`providerWorkflowVersion`、`prompt` 和 `cost`（`amountMinor` 与三字母 `currency`）。平台在首次出图前固定提供方，并使用现有媒体作业标识做幂等重试。

内部任务结果的 `imageProduction` 保存每视图的实际模型、工作流版本、提示词及来源、参考图版本或上传 ID、私有对象键、实测像素和成本。Seedream 记录实际请求的模型版本和提示词，网关记录回传值及来源。无法确认的收费等字段为 `null`。各轮候选记录实际文件、制作一致性检查和独立审核结论。失败的调用按执行标识和步骤记录错误码。图片制作会话每任务一条。平台完成实际候选的一致性检查后交给独立审核。临时故障沿用同一请求重试。专业图片制作中，独立审核的退回意见均缺乏有效引用时，原审核在同一会话复核同一张图一次。复核确认通过才采用，复核仍缺少退回依据时交回人工确认。


### 关键素材提示词审核

启用原生全剧规划和图片审核后，可在 API 设置 `STUDIO_ASSET_PROMPT_AGENTS='{"reviewer":"<独立审核 Agent UUID>"}'`。新项目从 `STUDIO_SERIES_PLAN_AGENTS.artDirector` 固定编写绑定，编写 Agent 须独立于提示词审核和成图审核。旧配置中的 `writer` 字段仍可读取，既有项目继续运行原快照。Worker 为全局及分集新增的人物、场景和道具执行此流程。启用专业图片制作前，提示词审核流程使用直连 Seedream。部署前运行 `python workflows/n8n/t08/generate.py --roles-env <path>`，为 Agent 服务安装新版注册并保留旧版注册。

每个素材任务的新版美术会话在同一项目和任务内续接。固定输入提供采用的视觉规范、素材简报、适用的角色档案及可引用的采用版本，请求正文指定本轮视图。主视角可选一个已固定的 `referenceVersionId`。分集原生结构化使用 `episode-breakdown-v3`，每项新增人物素材必须填写 `characterId`。同一角色新增造型时沿用该 ID 并分配新 `assetKey`，平台可将该角色已有的一个采用版本固定为新造型的参考。下游保留采用时的 `versionId`。已锁定的核心外观如需更新，通过新设计任务与采用记录交接。

编写 Agent 按本轮指定视图交付完整提示词、参考用法和可见验收项，独立审核 Agent 审核同一组内容。新版成图返工携带新增意见，并按 `approvedDraftTurn` 引用同会话的已审提示词。平台校验改稿保留已审必验项和已选参考版本。正面真实图像同时作为侧面、背面以及侧背面返工的参考，正面重做时侧背面一起更新。必验项来自原始 Idea 对该素材明确提出且可在静态图中观察的要求。美术规划可指导画风、构图和连续性，成图审核意见用于修正违反了原始要求的画面问题。提示词审核只拦下会让图片不能用或让验收项无法从静态图判断的问题，措辞偏好不构成返工，每轮最多三条意见。美术规划写得过细时由编写者删改；只有原始 Idea 与美术规划对同一身份特征互相矛盾时才返回 `upstream_conflict`。新执行中，`upstream_conflict` 计入改稿次数，由编写者以原始 Idea 为准改写后复审，用完改稿次数仍冲突时才以 `asset_prompt_upstream_conflict` 阻塞。成图审核使用 `image_reviewer/global-image-review-v2`，每条意见的 `criterion` 逐字引用该视图一条已审验收项，或填写画风不符、画错对象、缺少视图、文字或水印、结构崩坏之一。新版人物三视图还可指出三视图不一致或视角错误。Worker 舍弃对应不上的意见。专业图片制作对缺乏有效引用的审核结论走同图复核流程，旧执行全部舍弃时按通过采用。验收条件不比原验收项更严。新执行在首轮出图前和成图返修时都允许最多两次改稿。复审意见由平台按改稿差异核对：只保留指出上一轮意见未落实、或针对改稿新写入文字的意见；针对未改动原文、或实际就是审核上一轮建议文字的意见被舍弃并记入检查点，舍弃后没有剩余意见时改稿直接通过，交由成图审核把关。每条审核意见的修改建议（`change`）最长 600 个字符，引用原文（`quote`）最长 2000 个字符，可覆盖一条完整的生图提示词。审核通过后，Worker 使用原样的已审提示词调用已授权的图片提供方，并附上固定的参考图和生成参数。成图审核 v2 按已审的验收清单核对候选，并从已审提示词确认该素材的画风。多视图素材的拼版会缩小每一栏，审核可在剩余字节额度内收到各视图原图。收到原图时以对应原图核对细节。需要图片返工时，拟改动视图的提示词也先完成提示词审核。

提示词改稿续用本次素材执行的原编写会话。复审续用原审核会话，并显式提供上一轮核验通过的意见。等义表达符合原始要求时可以通过。要求恢复已删除的条件时，审核意见须指出原始 Idea 中的依据。返工依据必须能在当前稿该视图的提示词或验收项中找到。允许引用外层引号及省略号，省略号之间的原文须按顺序出现。没有可核对的返工依据或达到改稿上限后仍未通过时，任务保留待处理原因。提示词审核规则在一次执行开始时固定。

需要修改美术规划或提示词复审仍未通过时，任务会阻塞并记录原因。工作台需要先处理上游规划，重试沿用原有固定输入。分镜首帧继续使用现有流程。

异步图片工具可先返回 `202` 和 `{"status":"pending","jobId":"..."}`。Worker 用原幂等键再次提交以查询同一作业，直到收到含原作业 ID 和文件清单的响应。结果返回前生成状态由媒体工具持久化。

按 `record_outputs(execution, output)` 接入。登记函数收到通过叶子校验的成功包，并返回以输出槽位为键的引用，例如 `{"main": {"assetKey": "production:e1:s1:image", "kind": "image", "versionId": "<uuid>"}}`。每个声明槽位都应有返回值。返回的素材键和类型必须与对应描述一致。空 `outputs` 返回空字典。上传归属及对象校验在进入调度事务前完成，登记函数只写数据库。登记或生产写入抛出异常时，完成事务回滚，排除登记故障后可用同一执行重试回调。

工作流 HTTP 回调将 `media.workflow_outputs.prepare_workflow_outputs` 传给调度器。该函数校验上传归属和私有对象，然后返回写库用的登记函数。调度器先排除重复或过期执行并运行叶子结果校验，随后调用准备函数，最后在完成事务内再检查执行状态并调用登记函数。HTTP 入参、对象写入和版本读取见[素材与交付接入](media-integration.md)。

登记函数可从 `execution.task.schedule_id` 获取项目，从 `execution.snapshot["input"]` 取 `episodeNumber` 和 `shotNumber`。持久化行通过项目内集号、分集内镜号查找。工作台使用 `Episode.pk` 和 `Shot.pk` 作为 `episodeId` 和 `shotId`，在项目范围内解析。视频和合成交付中的 `kind` 都可以是 `video`，用 `task_type` 和输出槽位区分。

派生输出的 `assetKey` 由 v1 的 `production_asset_key` 生成。同一个镜头的候选图或视频共享素材键，每个输出槽位登记自己的版本。对白和音效的末尾编号按各自的输入顺序从 1 开始。全剧和分集的关键素材使用规划或结构化结果声明的 `assetKey`，`production:` 前缀保留给派生输出。

| 产物 | `assetKey` 示例 |
| --- | --- |
| 第 1 集第 2 镜的图和视频 | `production:e1:s2:image`、`production:e1:s2:video` |
| 第 1 集第 2 镜的首句对白和首个音效 | `production:e1:s2:dialogue:1`、`production:e1:s2:sound:1` |
| 第 1 集的成片、字幕和时间轴 | `production:e1:video`、`production:e1:subtitles`、`production:e1:timeline` |

生产任务按 `selectedSlot` 采用素材、分镜图或视频候选。选定素材续传到后续分集和分镜图，采用的分镜图用于首尾帧，逐句配音引用用于视频和合成，采用的视频及音效引用用于合成。引用都包含确切的 `versionId`。合成交付固定为 `video`、`subtitles`、`timeline`。全剧规划、剧本和结构化镜头使用已完成任务的结构化输出快照，作为后续任务的固定输入。

### 分镜续拍

`episode-breakdown-v2` 在每镜交付 `transition`。普通镜使用 `cut`，续拍使用 `continue` 并在生成任务创建时依赖同一集的上一镜。旧快照没有该字段时沿用旧规则。续拍输入的 `firstFrame` 为 `null`，`continuation` 固定上一镜采用视频及排他出点。工作流凭据只可为当前已接收的续拍请求该版本的限时读授权。视频输出同时登记 `handoff` 图像，合成固定输入保留同一个出点和素材引用。工具请求和部署顺序见 [T08 媒体接入](../workflows/n8n/README.md#媒体工具与私有上传)。

### 平台原生分镜图制作

启用平台原生关键素材制作后，可在 API 为新项目配置 `STUDIO_SHOT_IMAGE_AGENTS`。JSON 对象的 `director` 键绑定一个已启用的分镜导演 Agent UUID。项目创建时固定导演和已有图片审核 Agent 的绑定。未绑定分镜导演的项目沿用其原有的分镜图工作流。

用 `python workflows/n8n/t08/generate.py --roles-env <path>` 更新 Agent 岗位注册。分镜导演用 `shot-composition-v2` 交付首帧 `prompt` 和 `references`。每项引用写明固定的 `assetKey`、`versionId` 和 `view`。原生人物三视图可选择 `front`、`side` 或 `back`。旧单图和其他参考使用 `whole`。执行器只从具备采用记录的原生人物拼版裁栏。新版项目使用支持图片输入的分镜导演模型时，Agent 服务在图片字节预算内加载该镜固定的参考版本。

Worker 复用已有的图片工具和签名上传接口。普通镜请求的 `taskType` 为 `shot_image`，`plan.view` 为 `frame`，`plan.instructions` 是导演的提示词，`plan.references` 含本次选择的实际参考图。图片审核以 `shot-image-review-v1` 读取当前候选和本次使用的固定参考版本。单图上限为 8 MiB，审核的候选与参考合计上限为 16 MiB。审核通过后登记采用版本，可定向补做一次。

新建项目同时启用原生分集拆镜、原生分镜图和 Seedance 原生视频时，创建时固定采用 `episode-breakdown-v4` 和 `shot-design-v1`。分镜导演与图片审核使用不同的 Agent。已创建项目从自己的快照读取原绑定和契约。部署时先发布新版 Agent 与岗位注册，再开放新版项目创建。

分集拆镜 v4 将采用剧本的非空行按原顺序从 1 编号，导演在每镜返回 `sourceParagraphs`。平台核对编号和所引连续段落中的对白原文，再将固定镜头标识、段落原文、场景 ID、角色 ID 和时长写入单镜交付。可用造型与视角来自导演为本镜选定的资产及已采用的版本。分镜导演填写画面、表演、运镜、首帧与视频提示词。图片审核要求返工时，分镜导演在同一镜头会话引用原稿轮次，按审核意见改稿一次。普通镜出图使用该稿的 `prompt` 和裁出的采用参考图。

续拍镜在分镜图阶段完成同一份设计，交付应承接的可见状态，`references` 留空。视频 Worker 从前镜实际采用版抽取交接帧，再使用该镜的 `videoPrompt`、`continuityIn` 和 `continuityOut`。普通镜使用采用首帧及对应设计。采用的设计随分镜图任务输出保存，视频任务创建时固定该设计。

## 项目与工作台（T05）

`production.services.create_project(idea, *, project_id=None, definition_version=None)` 返回 `(project, root_task)`。项目主键是调度 UUID。创建时根任务类型为 `short_drama`，调度暂停，根任务等待。未指定版本时按部署配置为新项目选择版本，重放同一 UUID 时沿用原版本与 Agent 绑定。开始和暂停均通过 `set_enabled(project.pk, enabled)`。

生产域写入与对应工作流成功提交同步发生。

| 成功任务 | 生产数据 |
| --- | --- |
| `series_plan` | 写入 `Project.title`、`Project.plan`，按集序创建 `project.episodes` |
| `episode_script` | 写入 `Episode.script` |
| `episode_breakdown` | 按镜序创建 `episode.shots`，分镜说明与场景稳定键保存在 `Shot.spec` |
| `shot_image`、`shot_dialogue`、`shot_video`、`shot_sound` | 分别写入 `Shot.image`、`Shot.dialogue`、`Shot.video`、`Shot.sound` |
| `episode_edit` 第 1 版 | 将三类已采用引用写入 `Episode.deliveries` |

项目规划返回前，界面可用 Idea 的首行显示临时名称。任务状态和进度从根任务读取，任务树及执行历史按 `schedule_id` 查询。参见 [T01 调度接入说明](scheduler-integration.md)。公开接口见 [T05 工作台 API 接入](workbench-api.md)。
