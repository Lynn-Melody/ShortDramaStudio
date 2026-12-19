# 专业生产接入

## 创建项目

平台自动为任务选择对应的内置岗位。无需在项目、工作台或环境变量中填写岗位对应的 Agent ID。升级时可以移除旧的岗位 ID 映射，保留模型注册、连接凭据和工具参数。

首次使用时，在工作台「Agent 管理」中为以下八个岗位选择模型并启动。

- 编剧、剧本审核、美术总监、导演和分镜导演负责创作与镜头设计。
- 图片制作和质量审核需要支持图片输入的模型。质量审核负责素材提示词和成图审核，成片审核尚未开放。
- 视频制作需要读取首帧，开启自检时还要能读取候选视频的画面和音轨。当前粗剪保留视频原声，配音音效岗位暂不参与。

创建 `short_drama` 第 3 版项目时，API 用 `STUDIO_AGENT_SERVICE_URL` 和 `STUDIO_AGENT_MANAGEMENT_TOKEN` 读取九个固定岗位，核对唯一性、可用模型和启停状态。缺配置时返回 503，工作台保留草稿。同一 UUID 重放核对原始 Idea，复用已固定的岗位 ID 和参数。旧版项目不再接受重放。

在 Agent 服务配置[模型和连接](agent-service-api.md)。API 上的 `STUDIO_EPISODE_MAX_SHOT_DURATION_MS` 默认为 8000，可选 `STUDIO_IMAGE_FRAME_SIZE` 是包含整数 `width` 与 `height` 的 JSON 对象。Worker 使用 `STUDIO_AGENT_RUN_TOKEN` 调用 Agent，平台和 Agent 之间使用独立的 `STUDIO_AGENT_PLATFORM_TOKEN`。接入前请核对 [.env.example](../.env.example) 中的工具凭据。

编剧与剧本审核分别沿用同一任务下的会话。定向修改后原审核会话复核一次。分集脚本随采用稿传递 `nextEpisodeHandoff`。导演交付带出处和切镜方式的拆镜，分镜导演在每镜会话中固定首帧、表演、动作与承接要求。任务类及其校验见[生产流程](production-flow.md)与[生产样例](../contracts/production-v1.examples.json)。

## 图片制作

美术总监编写关键素材提示词。质量审核岗位在独立会话审核提示词和实际候选。图片制作记录各视图、参考图、候选与自检结果。只有成图审核通过且对应到同一上传 ID 的文件才可采用。退回时保留已通过的独立视图，修订基准图时重做依赖视图。

Worker 配置 `STUDIO_SEEDREAM_IMAGES=1` 后，原生关键素材和分镜首帧直接调用北京方舟的 `doubao-seedream-5-5-261028`。优先使用 `STUDIO_SEEDREAM_API_KEY`，留空时复用 `STUDIO_SEEDANCE_API_KEY`，共享 Key 需要同时授权对应的两个模型。每次传入一个视图的提示词和实际参考图，生成单张 JPEG 并写入平台私有对象存储。人物正、侧、背视图固定使用竖版 `1584x2816`，让全身人物和手部等细节占满画面；其他视图使用 `2K` 档，由模型按提示词决定画幅。分镜导演最多选择九张参考图，保留一次返工时传入上一版的能力。每个视图在提交前登记本地请求标识，已入库的结果可恢复；已登记且无入库结果时通过现有外部作业核查流程处理，避免自动重复提交。 [Seedream 5.5 接口](https://docs.volcengine.com/docs/ark/seedream-5-5?lang=zh)

Seedream 读取响应最多等待 90 秒，连接最多等待 5 秒，两者均受当前执行的剩余时间限制。等待期间持有当前执行锁，后续领取可从私有存储恢复已写入的视图。请求的 `X-Client-Request-Id` 使用本地登记的请求标识，可与已开启投递的方舟调用日志关联。

也可通过 `STUDIO_IMAGE_MEDIA_URL` 与 `STUDIO_IMAGE_MEDIA_TOKEN` 使用外部图片工具，复用 `POST /generate` 和 `POST /upload` 的媒体清单及签名上传接口。未启用 Seedream 时使用该工具，已登记作业的执行沿用其登记的提供方。外部工具按 `Idempotency-Key` 复用作业，键由执行 UUID 与 `viewStep` 生成。两种方式都由 Worker 校验实际文件、组装多视图并把同一候选交给审核和采用事务。

本地测试覆盖固定媒体工具与模拟 Seedream 响应。真实生成和画面质量由部署时配置的生图提供方和视觉网关验证。图片审核结果由 Agent 运行记录保留，Worker 在审核没有通过时不登记采用版本。

## 人物声线

Worker 需配置 `STUDIO_MINIMAX_API_KEY`。

全剧编剧为有台词的角色填写 `voiceDescription`。角色的 `name` 是采用记录中的标识，在同一全剧规划内保持唯一。Worker 调用国内版 MiniMax 音色设计接口，每轮以同一段台词生成两条 MP3，逐条存入私有对象存储，再一起发布候选。制片在任务的产出面板试听后采用一条，或退回本轮并用现有重试操作生成下一批。全局素材任务的 `voices` 记录角色名和确切的音频素材版本，历史音频版本可继续用作分镜带声直出的参考。 [MiniMax 音色设计接口](https://platform.minimax.cn/docs/api-reference/voice-design-design)

## 人工审核

在 `.env` 用 `STUDIO_HUMAN_REVIEW` 列出创建弹窗默认勾选的审核节点，例如 `seriesStory,characterFront,aiReviewOverride`，默认为空，并重建 API 容器。用户可在创建时逐项调整，清空可关闭全部节点。平台保存该项目的 `humanReview`，创建后只读，旧项目缺少此字段时全部关闭。`STUDIO_REVIEW_REMIND_AFTER` 设置超时待审的秒数，默认 7200。节点规则见[人工审核设计](human-review-design.md)。

## 分镜带声直出

默认启用视频模型自检。需要跳过视频模型自检时，在 `.env` 设置 `STUDIO_VIDEO_SELF_CHECK=0`，并重建 API 和 Agent 服务容器。两者必须使用相同设置。视频制作可选支持图片输入的模型。平台在创建项目时保存 `videoSelfCheck`，旧项目缺少此字段时仍要求自检。调整模型时请确保它仍能处理在途项目。

关闭后，平台仍按分镜生成带声视频并核验视频轨、音轨和时长。技术检查通过后直接采用，在 `videoProduction.candidates[].selfCheck.decision` 记录 `skipped`。不会生成自检预览、发起模型复审或依据审核意见重做视频。图片审核、首帧检查及续拍交接不变。

Worker 需配置 `STUDIO_SEEDANCE_API_KEY`，并能运行 FFmpeg 和 FFprobe。

Worker 使用火山方舟北京地域的 Seedance 2.5 标准版，以 `generate_audio=true` 提交任务。模型收到原分镜画面要求与全剧视觉规范、结构化对白与音效。单镜还附采用的运动提示词和承接约束。Worker 从项目私有存储内读取精确版本，把 PNG、JPEG 或 WebP 图片及 WAV 音色片段内联传入。图片需符合模型尺寸约束，宽和高为 300–6000 像素，宽高比为 0.4–2.5。续拍沿用同集上一镜的采用版视频与排他出点，由 FFmpeg 抽出并登记出点前的最后一帧，将该帧作为下一镜参考。请求的目标时长按预计时长向上取整，范围为 4–30 秒。含说话人的请求使用方舟全模态参考模式，在提示中指定首帧参考。无对白时使用专用首帧模式。 [创建视频生成任务](https://docs.volcengine.com/docs/ark/create-video-generation-task-api?lang=zh) · [Seedance 2.5 提示词指南](https://docs.volcengine.com/docs/ark/seedance-2-5-prompt-guide?lang=zh)

首轮只接收用全剧规划中固定角色名标注的说话人，含旁白和画外音。Worker 在导演提示中列出固定名字。平台按对白中角色首次出现的顺序编号，每个角色只给一段参考。声线必须是该角色已经采用的确切试音版本。缺少映射将阻塞该镜。Worker 将选择版解码为单声道 WAV，去除开头静音后截取最多 3 秒，每段至少 2 秒，最多 10 段、总计不超过 30 秒。声音由模型按提示中的角色与音频编号匹配。音色一致性、对白完整度与全模态模式的首帧衔接效果需以真实样片验收。方舟限制直接提交含真人脸的参考图和视频。 [Seedance 2.5 能力与规格](https://docs.volcengine.com/docs/ark/seedance-2-5?lang=zh)

管理执行在发起请求前登记供应商请求意图，接单后立即登记 `seedance-video` 作业。Worker 重启后通过这一作业 ID 查询，状态为 queued 或 running 时继续同一执行，输出上传成功后可从原私有槽位恢复。接单结果不明确时进入供应商核查，禁止自动重复提交。查询失败、作业终态和文件校验失败通过既有工作台执行信息呈现。核查人需在方舟查询作业，确认前一执行的请求及作业均已停止，再以既有供应商核查接口确认和重试。Worker 只从 `STUDIO_SEEDANCE_RESULT_HOSTS` 所列域名及其子域下载 HTTPS 结果，默认 volces.com。下载不附 API 凭据。 [查询视频生成任务](https://docs.volcengine.com/docs/ark/get-video-generation-task-api?lang=zh)

完成时登记验证过视频轨、音轨和实测时长的原始 MP4。合成固定输入沿用 video 素材引用，使用 `nativeAudio.hasDialogue` 标记视频已含原声及是否有未定时对白，剪辑工具应直接保留这一视频的音轨。上一镜 `nativeAudio.hasDialogue` 为 true 时，续拍必须使用整镜尾部。

每个任务复用 `<taskId>/video` 会话。Agent 根据采用首帧或实际交接帧及可选尾帧给出执行指令。Worker 核验原始 MP4 的视频轨、音轨和时长。启用自检时，转出带声预览送同一会话自检。生成缺陷只允许一次返工，保留原参考、固定分镜和首轮执行要求，叠加本次修正指令，单独登记 `seedance-video-repair` 作业。上游问题保留证据与责任岗位，停止该镜。每轮提交前独立登记 `VideoSubmission`，接单状态未知时需核查。成功任务的 `videoProduction` 记录镜头 ID、参考、模型参数、提示词、各轮上传与作业 ID、自检及供应商返回的用量与成本，费用未知时为 `null`。启用自检的项目仅采用自检通过的原片。

## 原声粗剪

所有分镜就绪后运行第 3 版 `episode_edit`。Worker 使用 FFmpeg 对齐首镜画布，等比缩放并补边，按采用版和续拍出点拼接，统一编码 H.264 与 48 kHz AAC。整集 MP4、按镜粗对齐的 WebVTT 和 `native-rough-cut-v1` JSON 时间轴使用原交付接口。时间轴的 `clips` 按镜号列出源版本、源时长、保留范围、节目起止毫秒、对白及交接帧。通过时间轴摘要校验已经上传的文件，恢复时补齐缺项。三项均验证成功后写入 `Episode.deliveries`。

## 旧项目退役

升级前备份平台库、Agent 库、凭据及私有对象，在隔离副本演练。暂停旧项目并排空执行，先用原版本核查所有不确定作业，停止旧 API 和 Worker 后再迁移。平台迁移只停用具有明确项目记录、根任务为 `short_drama` 且调度与根版本一致的第 1、2 版项目。仍有活动执行时中止升级。新项目和其他调度保持原状。

在平台容器中执行以下命令。前两条列出已退役 UUID 和单个项目的任务数、保留对象清单。保存清单并核对备份后，最后一条可删除该项目在平台库中的关联记录。

```sh
python apps/backend/manage.py retire_projects
python apps/backend/manage.py retire_projects --project <UUID>
python apps/backend/manage.py retire_projects --project <UUID> --apply
```

执行前请再次核查 Agent 服务与外部供应商，停用旧进程。启用中的调度、活动租约、未核查的请求或跨项目关联会阻止清理。命令不删除用户、独立 Agent 会话、对象、存储桶或卷。对象的保留与回收由存储管理员按清单逐项核实。
