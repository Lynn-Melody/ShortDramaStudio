# 集成与合并

## 巡检

北京时间每天 09:00–23:00（不含 23:00），09:00 首轮。队列空时从 09:00 起每 2 小时巡检，末轮 21:00。有待处理的非草稿 PR 时每 30 分钟巡检，末轮 22:30。作者通知时可随时处理。按本轮处理后的队列切换频率，查询失败不能视为空队列。

先过滤目标为 `main` 的开放非草稿 PR。可用脚本调度时，在唤醒审核或合并会话前执行以下只读查询。成功且返回空数组即结束本轮。有候选时按依赖顺序处理，无 CLI 时可查看仓库 Pull Requests 页面。

```powershell
gh pr list --base main --state open --draft=false --json number,headRefOid,url
```

## 逐项核验

- 用 `gh pr view <PR编号> --json headRefOid` 取当前提交号。以 `main` 上的[风险规则](../AGENTS.md)核对整份 PR，确认前置 PR 已合并、阻塞项已解决、自检或独立审核证据覆盖当前提交。只在符合[审核有效性](development-guide.md#审核有效性)时沿用旧结论。
- GitHub 对 `main` 强制执行 PR 合入、分支包含最新 `main` 和 `quick`、`verify` 两项必需检查，管理员同样受限。合并负责人核对审核证据和合入顺序。用 `gh pr checks <PR编号>` 或 PR 页面按 [PR CI 规则](development-guide.md#核对-pr-ci)核对同一提交的检查，包括纯文档的唯一跳过例外。检查 `Record tested PR merge parents` 日志，两个父提交须依次为当前 `main` 和 PR 最新提交。
- 分支落后时可用 GitHub 的 Update branch 更新，重新核对审核有效性和新提交的 PR CI。有冲突时交回作者。证据不全、检查未通过或无法核验时记录原因，留待后续巡检。

## 合入和验收

全部通过后立即执行 `gh pr merge <PR编号> --merge --match-head-commit <已核验提交号>`。不使用自动合并。提交号或合并条件变化时重新核验，避免合入未经复核的提交。

核对 GitHub 的合并结果，记录 PR、已核验提交和合入提交。跨模块行为变更在集成结果上用两集四镜样例验收，覆盖项目创建到交付、暂停继续、Worker 重启和可恢复失败。记录结果，修复交由作者。
