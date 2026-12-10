"""Advance the review of a draft and its continuity handoff as one result."""

from scheduler.tasks import Completed, Failed

from .series_plan_workflow import REVISION, reviewed_draft_step


def episode_script_step(results, *, published_review=False):
    outcome = reviewed_draft_step(
        results, contract="episode-script", version="v2",
        published_review_version="episode-script-review-v3" if published_review else None,
        draft_instruction=(
            "依据平台固定的分集大纲、全剧设定、人物、素材及上一集承接要点 previousEpisodeHandoff（如有），"
            "提交本集分场正文 script 和下集承接要点 nextEpisodeHandoff。"
            "简要记录本集结束时需要承接的人物状态及知情范围、关键道具归属与未解伏笔。"
            "只写剧本已经建立的事实，无需承接时返回空字符串。"
        ),
        review_instruction=(
            "依据平台固定的分集大纲、全剧设定、人物、素材及上一集承接要点 previousEpisodeHandoff（如有），"
            "审核分集剧本及同一稿的 nextEpisodeHandoff。"
            "核对本集承接和下集要点，将矛盾或遗漏的必需承接事实列为必改项。"
        ),
        revision_instruction=(
            REVISION + "返工时参考平台固定的 previousEpisodeHandoff（如有），提交与改稿对应的 nextEpisodeHandoff。"
        ),
    )
    if isinstance(outcome, Completed):
        if "nextEpisodeHandoff" not in outcome.output:
            return Failed("agent_step_failed", "The adopted episode draft omitted its continuity handoff.")
        return Completed({"data": outcome.output, "outputs": []})
    return outcome
