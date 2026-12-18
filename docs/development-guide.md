# 开发与交接

按[协作指南](../AGENTS.md)核对任务和风险。仅本地交付时，报告分支、提交号（如有）、验证结果和停止步骤，不推送或开 PR。

## 开发和验证

在分配的独立 worktree 和任务分支上工作。复杂任务拆成可验证的步骤，每步补充或更新相关测试，通过对应验证后再提交。只暂存本任务的文件，用 `git diff --cached` 核对范围。若格式化钩子暂停提交，检查差异再重新暂存对应文件。

共享接口的字段或行为变化时，同步受影响的 OpenAPI、生成类型和调用示例，由实际调用方核对兼容性。例如工作台 API 响应变化后，更新公开契约和前端类型，请工作台 Agent 核对页面调用。

按验收标准和 [README](../README.md#本地安装与验证) 运行相关测试，记录实际命令和结果。协作指南和文档校验改动在根目录运行 `node --test docs/production-flow.test.cjs prototype/prototype.test.cjs`。

## 使用本机编程工具委派任务

例如，GPT（Codex）主代理先确定接口和验收标准，再让 Claude Code 实现复杂逻辑，DeepSeek Harness 并行搜索调用方、设计边界用例。常规实现、测试编写和文档整理也可交给 DeepSeek。主代理根据依赖、可用额度和总成本选择执行者，核对差异、测试结果及遗留问题，负责集成验收。

- 分派前核对工具、实际模型、权限和费用授权。用新会话交代目标、范围、依赖和验收标准，告知子代理未经明确授权不得再派生子代理。不要传入密钥和无关内容。
- 只读任务使用只读权限。需要写入时，给执行者分配独立的任务 worktree 和可改文件，避免并发修改同一文件。工具不可用时按相同标准改派。
- 独立审核另开只读会话。例如，GPT 编写的标准风险改动可交给 Claude Code 审核。按实际模型核对[审核要求](../AGENTS.md#风险与审核)，换用同一模型的另一个客户端仍算同一模型。高风险仍需 GPT 和 Claude 分别审核。

### 让 dsh 复用桌面端登录

在同一系统用户下登录 DeepSeek 桌面端。首次使用时先运行 `dsh headless --help` 初始化配置。备份 `$DSH_HOME/profiles/headless/cordis.patch.yml`（默认在 `~/.dsh/profiles/headless/cordis.patch.yml`）。将以下配置合入顶层 YAML 列表。空列表 `[]` 可直接替换，已有相同 `id` 时更新对应项，保留其他配置。配置只存于本机，无需复制登录令牌或 API 密钥。

```yaml
- id: credentials
  disabled: false
- id: authorization
  disabled: false
- id: deepseek-account
  disabled: false
- id: agent-default-model
  config:
    provider: deepseek-account
    model: deepseek-flash
```

这样新建的 `dsh headless` 会话默认走账号登录并使用 DeepSeek Flash，无需传 `--patch`。此设置适用于该用户的所有 headless 任务。若提示缺少凭据，先核对当前用户、`DSH_HOME`、桌面登录状态和 `provider`。要恢复原设置，换回备份。

### 只读调用示例

在任务 worktree 中运行。以下是两个独立示例，按需选择。命令可能消耗模型额度。

```powershell
dsh headless --permission-mode read-only --approval-policy never --json '只读检查 AGENTS.md，列出分工规则的边界用例。不要修改文件或派生子代理。'
claude -p --model sonnet --effort medium --strict-mcp-config --no-session-persistence --tools Read --permission-mode dontAsk --output-format json '只读检查 AGENTS.md 和 docs/development-guide.md 中的审核要求是否一致。不要修改文件或派生子代理。'
```

先确认退出码为 0，再核对实际交付。dsh 逐行输出 JSON，取 `type` 为 `final` 的事件。只有 `final.reason.kind` 为 `completed` 才算运行完成，结果取 `final.text`。Claude Code 确认 `is_error` 为 `false` 后读取 `result`。正式送审时还要按[审核手册](review-guide.md)提供指定提交的差异和审核材料。

## 草稿、审核与交接

1. 推送任务分支到 `origin` 后立即向 `main` 开草稿 PR，注明任务编号（如有）、范围、依赖和风险级别。任务分支推送不触发 CI，PR CI 是唯一的 CI 门禁。用 `git rev-parse HEAD` 获取完整提交号。
2. 可与 CI 并行自检或送审。低风险由作者记录自检范围、结果和提交号。标准和高风险由作者或协调方新开独立、只读、全新上下文的审核会话，可用 `claude -p` 或 `codex exec`。按[审核手册](review-guide.md)提供材料，标明每位审核者对应的提交号。
3. 作者在本地处理 CI 失败和阻塞项，补回归测试后推送。提出阻塞意见的审核者复核修复，其他所需审核按下文更新。每次推送都更新 PR 证据。
4. 仅在同一提交所需的自检或审核全部通过、阻塞项已解决且 PR CI 成功后，才将 PR 标记为可审阅。在 PR 写明最新提交号、各份结论和对应提交号、本地验证、PR CI 链接。转正式后通知集成与合并负责人，附 PR 链接和提交号。

## 审核有效性

仅合入 `main` 的更新可保留原结论。核对新提交恰有两个父提交，分别是已核验提交和本次合入的远端 `main` 提交。运行 `git fetch origin main`，再用 `git merge-base --is-ancestor "<main 父提交>" origin/main` 确认来源。按实际顺序运行 `git merge-tree --write-tree "<第一父提交>" "<第二父提交>"`，须成功退出且结果树等于 `git rev-parse "<新提交号>^{tree}"`。在 PR 记录父提交、树和沿用的证据，仍须新提交通过 PR CI。

其他新提交、无法确认父提交来源、合并冲突或结果树不一致时，由原审核者各自复核 `git diff "<已审提交号>..<新提交号>"`，低风险由作者重新自检。重新判断整份 PR 风险，升级时补齐审核，新增审核者初审完整差异。

## 核对 PR CI

```powershell
gh pr checks "<PR编号>" --watch
gh run list --branch "<任务分支>" --commit "<最终提交号>" --event pull_request --json databaseId,workflowName,headSha,status,conclusion,url
gh run view "<CI 运行 ID>" --json headSha,status,conclusion,url
```

也可在 PR 页面核对。查找最新对应的 `Development checks` 运行，要求 `headSha` 为当前送审提交，`conclusion` 为 `success`。工作流未登记、跳过、取消或无法查看时，记录状态并保留草稿。

[工作流](../.github/workflows/development.yml)按 GitHub 测试合并提交的差异分类。必须确认 `scope` 和 `verify` 成功。仅当 `scope` 成功判定全部改动为根目录 `AGENTS.md`、`README.md` 或 `docs/` 下的 Markdown 时，才允许 `quick` 跳过。此时 `verify` 核对父提交、补丁空白、文档和原型。其他 PR 必须同时通过 `quick` 与 `verify`，包括修改 `docs/production-flow.test.cjs` 的 PR。

排查失败时，先看 `quick` 的补丁、文档、原型、Django/PostgreSQL 和前端检查，再看 `verify` 的合并父提交、Compose、私有存储和浏览器链路。集成服务范围以工作流的 `Choose integration services` 步骤为准。

### CI 镜像准备

两个作业都用 Docker 内置的 BuildKit，避免额外下载构建器镜像。若运行器未启用 containerd 镜像存储，[准备步骤](../.github/actions/prepare-images/action.yml)先开启它以支持 GitHub Actions 构建层缓存。PostgreSQL 和 Python 共用的镜像归档按平台、脚本版本和 UTC 周次更新。MinIO 沿用按 Dockerfile 内容缓存的成品镜像，只有未命中时才准备 Go 和 Debian。工作台构建前准备 Node。

[拉取脚本](../.github/ci/pull-images.sh)先检查本机镜像。缺少时按同名标签依次尝试 Amazon ECR Public 的 Docker 官方镜像和 Docker Hub，每次拉取限时 30 秒。两处都失败后分别等 5 秒和 15 秒再试。每个镜像最多三轮，PostgreSQL 和 Python 合计限时 210 秒。重试耗尽或超过总时限即失败。镜像就绪后，归档保存失败只告警，避免缓存故障中断测试。

在仓库根目录用 `bash .github/ci/test-pull-images.sh` 离线验证缓存命中、回退和退避。更新 Compose 或 Dockerfile 的基础镜像时同步 CI 中的标签，运行文档检查。
