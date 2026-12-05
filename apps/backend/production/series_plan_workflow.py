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
                        revision_instruction=REVISION):
    review_prompt = review_instruction + REVIEW_INSTRUCTIONS
    review_version = f"{contract}-review-{version}"
    if "draft" not in results:
        return AgentStep("draft", "writer", "screenwriter", f"{contract}-draft-{version}", draft_instruction)
    draft = results["draft"]["data"]
    if "review" not in results:
        return AgentStep("review", "reviewer", "script_reviewer", review_version, _prompt(review_prompt, draft=draft))
    review = results["review"]["data"]
    if review["decision"] == "通过":
        return Completed(draft)
    if "revise" not in results:
        return AgentStep("revise", "writer", "screenwriter", f"{contract}-revision-{version}",
                         _prompt(revision_instruction, draft=draft, review=review), (results["draft"]["turnNo"],))
    revision = results["revise"]["data"]
    if revision["action"] == "retain":
        return Completed(draft) if review["decision"] == "建议修改" else REVIEW_LIMIT
    if "recheck" not in results:
        return AgentStep("recheck", "reviewer", "script_reviewer", review_version,
                         _prompt(review_prompt + "复核改稿及此前意见。",
                                 original=draft, priorReview=review, revision=revision),
                         (results["review"]["turnNo"],))
    return Completed(revision["draft"]) if results["recheck"]["data"]["decision"] == "通过" else REVIEW_LIMIT


def story_step(results):
    return reviewed_draft_step(
        results, contract="series-plan", version="v1",
        draft_instruction="按全剧规划岗位约定交付 title、world、characters、episodes。Idea 已在平台固定输入中。",
        review_instruction="依据平台固定 Idea 审核全剧规划。",
    )


def visual_step(results):
    if "art" in results:
        return Completed(results["art"]["data"])
    return AgentStep("art", "artDirector", "art_director", "series-plan-art-v1",
                     "依据固定输入中的 Idea 和已采用稿 plan，交付 visualGuide 和 assets。每个 assetKey 必须唯一。")
