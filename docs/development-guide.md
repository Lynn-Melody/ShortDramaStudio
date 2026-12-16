# 开发与交接

按[协作指南](../AGENTS.md)核对任务和风险。仅本地交付时，报告分支、提交号（如有）、验证结果和停止步骤，不推送或开 PR。

## 开发和验证

在分配的独立 worktree 和任务分支上工作。复杂任务拆成可验证的步骤，每步补充或更新相关测试，通过对应验证后再提交。只暂存本任务的文件，用 `git diff --cached` 核对范围。若格式化钩子暂停提交，检查差异再重新暂存对应文件。

共享接口的字段或行为变化时，同步受影响的 OpenAPI、生成类型和调用示例，由实际调用方核对兼容性。例如工作台 API 响应变化后，更新公开契约和前端类型，请工作台 Agent 核对页面调用。

按验收标准和 [README](../README.md#本地安装与验证) 运行相关测试，记录实际命令和结果。协作指南和文档校验改动在根目录运行 `node --test docs/production-flow.test.cjs prototype/prototype.test.cjs`。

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
