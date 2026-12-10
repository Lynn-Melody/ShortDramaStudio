"""Business decisions for the managed story and visual planning phases."""

import json
from dataclasses import dataclass

from scheduler.tasks import Completed, Failed


REVIEW_INSTRUCTIONS = (
    "decision 只能为通过、建议修改、定向返工。"
    "将可选意见放进 suggestions、必改项放进 requiredChanges。"
    "每条意见填写 location、evidence、impact、acceptance。通过时两个数组为空。"
)
REVISION = (
    "逐条回应审核意见，在 rationale 中说明取舍。若仅有可选建议且全部保留原稿，返回 action=retain。"
    "有改动时返回 action=revise 和完整 draft。有必改项时必须提交改稿。"
)
REVIEW_REJECTED = Failed("script_review_rejected", "Script review requires an upstream decision.")
REVIEW_LIMIT = Failed("script_review_limit", "The draft still requires changes after one revision.")


@dataclass(frozen=True)
class AgentStep:
    key: str
    binding: str
    role: str
    version: str
    prompt: str
    preserve: tuple[int, ...] = ()


def _prompt(instruction, **context):
    if not context:
        return instruction
    return instruction + "\n" + json.dumps(context, ensure_ascii=False, separators=(",", ":"))


def reviewed_draft_step(results, *, contract, version, draft_instruction, review_instruction,
                        revision_instruction=REVISION, published_review_version=None):
    published_review = published_review_version is not None
    review_prompt = review_instruction if published_review else review_instruction + REVIEW_INSTRUCTIONS
    review_version = published_review_version or f"{contract}-review-{version}"
    approved = "PASS" if published_review else "通过"
    if "draft" not in results:
        return AgentStep("draft", "writer", "screenwriter", f"{contract}-draft-{version}", draft_instruction)
    draft = results["draft"]["data"]
    if "review" not in results:
        return AgentStep("review", "reviewer", "script_reviewer", review_version, _prompt(review_prompt, draft=draft))
    review = results["review"]["data"]
    if review["decision"] == approved:
        return Completed(draft)
    if published_review and review["decision"] == "REJECT":
        return REVIEW_REJECTED
    if "revise" not in results:
        draft_turn = results["draft"]["turnNo"]
        if published_review:
            prompt = _prompt(revision_instruction + "以本会话 draftTurn 指定轮次的完整回复为原稿。",
                             draftTurn=draft_turn, review=review)
        else:
            prompt = _prompt(revision_instruction, draft=draft, review=review)
        return AgentStep("revise", "writer", "screenwriter", f"{contract}-revision-{version}", prompt, (draft_turn,))
    revision = results["revise"]["data"]
    if revision["action"] == "retain":
        return Completed(draft) if not published_review and review["decision"] == "建议修改" else REVIEW_LIMIT
    if "recheck" not in results:
        review_turn = results["review"]["turnNo"]
        if published_review:
            prompt = _prompt(review_prompt + "按本会话 reviewTurn 指定轮次的初稿及意见复审改稿。",
                             reviewTurn=review_turn, revision=revision)
        else:
            prompt = _prompt(review_prompt + "复核改稿及此前意见。",
                             original=draft, priorReview=review, revision=revision)
        return AgentStep("recheck", "reviewer", "script_reviewer", review_version, prompt, (review_turn,))
    decision = results["recheck"]["data"]["decision"]
    if published_review and decision == "REJECT":
        return REVIEW_REJECTED
    return Completed(revision["draft"]) if decision == approved else REVIEW_LIMIT


def story_step(results, *, published_review=False):
    return reviewed_draft_step(
        results, contract="series-plan", version="v1",
        published_review_version="series-plan-review-v2" if published_review else None,
        draft_instruction="按全剧规划岗位约定交付 title、world、characters、episodes。Idea 已在平台固定输入中。",
        review_instruction="依据平台固定 Idea 审核全剧规划。",
    )


def visual_step(results):
    if "art" in results:
        return Completed(results["art"]["data"])
    return AgentStep("art", "artDirector", "art_director", "series-plan-art-v1",
                     "依据固定输入中的 Idea 和已采用稿 plan，交付 visualGuide 和 assets。每个 assetKey 必须唯一。")
