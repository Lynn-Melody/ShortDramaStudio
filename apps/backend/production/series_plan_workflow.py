"""Business decisions for the managed story and visual planning phases."""

import json
import re
from dataclasses import dataclass

from rest_framework.exceptions import ValidationError

from contracts.production_v1 import ART_PLAN_V2, SeriesStoryData, SeriesVisualPlanData, validated
from scheduler.tasks import Completed, Failed

from . import human_review
from .human_review_workflow import HOLD, consume, hold, next_round, previous_comment


REVISION = (
    "逐条回应审核意见，在 rationale 中说明取舍。若仅有可选建议且全部保留原稿，返回 action=retain。"
    "有改动时返回 action=revise 和完整 draft。有必改项时必须提交改稿。"
)
REVIEW_REJECTED = Failed("script_review_rejected", "Script review requires an upstream decision.")
REVIEW_LIMIT = Failed("script_review_limit", "The draft still requires changes after one revision.")
SERIES_STORY = "series_story"
HUMAN_REVISE = "human-revise"
HUMAN_REVISION = (
    "以本会话 draftTurn 指定轮次的完整回复为原稿，按 humanComment 中的人工审核意见定向修改。"
    "人工意见均为必改项，返回 action=revise、rationale 和完整 draft，在 rationale 中逐条说明改法。"
)


@dataclass(frozen=True)
class AgentStep:
    key: str
    role: str
    version: str
    prompt: str
    preserve: tuple[int, ...] = ()


def _prompt(instruction, **context):
    if not context:
        return instruction
    return instruction + "\n" + json.dumps(context, ensure_ascii=False, separators=(",", ":"))


def reviewed_draft_step(results, *, contract, version, draft_instruction, review_instruction,
                        review_version, revision_instruction=REVISION):
    if "draft" not in results:
        return AgentStep("draft", "screenwriter", f"{contract}-draft-{version}", draft_instruction)
    draft = results["draft"]["data"]
    if "review" not in results:
        return AgentStep("review", "script_reviewer", review_version, _prompt(review_instruction, draft=draft))
    review = results["review"]["data"]
    if review["decision"] == "PASS":
        return Completed(draft)
    if review["decision"] == "REJECT":
        return REVIEW_REJECTED
    if "revise" not in results:
        draft_turn = results["draft"]["turnNo"]
        prompt = _prompt(revision_instruction + "以本会话 draftTurn 指定轮次的完整回复为原稿。",
                         draftTurn=draft_turn, review=review)
        return AgentStep("revise", "screenwriter", f"{contract}-revision-{version}", prompt, (draft_turn,))
    revision = results["revise"]["data"]
    if revision["action"] == "retain":
        return REVIEW_LIMIT
    if "recheck" not in results:
        review_turn = results["review"]["turnNo"]
        prompt = _prompt(review_instruction + "按本会话 reviewTurn 指定轮次的初稿及意见复审改稿。",
                         reviewTurn=review_turn, revision=revision)
        return AgentStep("recheck", "script_reviewer", review_version, prompt, (review_turn,))
    decision = results["recheck"]["data"]["decision"]
    if decision == "REJECT":
        return REVIEW_REJECTED
    return Completed(revision["draft"]) if decision == "PASS" else REVIEW_LIMIT


def story_step(results):
    return reviewed_draft_step(
        results, contract="series-plan", version="v1",
        review_version="series-plan-review-v2",
        draft_instruction="按全剧规划岗位约定交付 title、world、characters、episodes。Idea 已在平台固定输入中。",
        review_instruction="依据平台固定 Idea 审核全剧规划。",
    )


def _reviewed_story(results):
    """The draft turn and final script review behind the story the reviewer passed."""
    if "recheck" in results:
        return results["revise"]["turnNo"], results["recheck"]["data"]
    return results["draft"]["turnNo"], results["review"]["data"]


def _story_hold(request, checkpoint, story):
    """Hand the adopted story to a person. A draft that does not fit the story contract cannot be reviewed."""
    try:
        validated(SeriesStoryData, story["draft"])
    except ValidationError:
        return Failed("agent_step_failed", "全剧故事改稿不符合格式，不能交付人工审核。")
    return hold(
        request.execution_id, {**checkpoint, "story": story}, SERIES_STORY,
        subject={"draftTurn": story["draftTurn"]},
        context={"story": story["draft"], "aiReview": story["aiReview"],
                 "previousComment": previous_comment(checkpoint, SERIES_STORY)},
        round=next_round(checkpoint, SERIES_STORY),
    )


def series_story_step(request, inputs, checkpoint):
    """Story planning with the optional person's final approval after the script reviewer passes it."""
    results = checkpoint.get("results", {})
    if not human_review.enabled(inputs, "seriesStory"):
        return story_step(results)
    rest = {key: value for key, value in checkpoint.items() if key != "runId"}
    if HOLD in checkpoint:
        review, rest = consume(rest)
        if review.decision == "approve":
            return Completed(rest["story"]["draft"])
        # The revision goes straight back to the person, not to the script reviewer.
        return {**rest, "humanComment": review.comment}
    if "story" not in checkpoint:
        step = story_step(results)
        if not isinstance(step, Completed):
            return step
        turn, ai_review = _reviewed_story(results)
        return _story_hold(request, rest, {"draftTurn": turn, "draft": step.output, "aiReview": ai_review})
    story = checkpoint["story"]
    if HUMAN_REVISE not in results:
        prompt = _prompt(HUMAN_REVISION, draftTurn=story["draftTurn"], humanComment=checkpoint["humanComment"])
        return AgentStep(HUMAN_REVISE, "screenwriter", "series-plan-revision-v1", prompt, (story["draftTurn"],))
    revision = results[HUMAN_REVISE]
    if revision["data"]["action"] != "revise":
        # The producer asked for a change; holding the unchanged draft again would only cost another review round.
        return Failed("story_human_revision_retained", "编剧未按人工意见修改故事稿。")
    story = {**story, "draftTurn": revision["turnNo"], "draft": revision["data"]["draft"]}
    rest = {key: value for key, value in rest.items() if key != "humanComment"}
    rest["results"] = {key: value for key, value in results.items() if key != HUMAN_REVISE}
    return _story_hold(request, rest, story)


_HEX_COLOR = re.compile(r"#(?:[0-9A-Fa-f]{6}|[0-9A-Fa-f]{3})(?![0-9A-Za-z])")
_MEASUREMENT = re.compile(r"\d+(?:\.\d+)?\s*(?:cm|mm|px|厘米|毫米|公分|像素|米|m(?![a-zA-Z])|°|度|%)")
_REVIEW_WORDING = ("验证", "测量", "像素级", "验收")
_MULTI_ANGLE = ("三视图", "多角度", "三角度", "三个角度", "多个角度")
ART_FINDINGS_LIMIT = 12


def art_plan_findings(idea, plan, art):
    """Return fragments that turn a reusable reference into a one-shot spec. Text from the Idea is kept."""
    findings = []

    def add(target, text, reason):
        if text not in idea and len(findings) < ART_FINDINGS_LIMIT and (target, text) not in {
            (item["target"], item["text"]) for item in findings
        }:
            findings.append({"target": target, "text": text, "reason": reason})

    def scan(target, text):
        for match in _HEX_COLOR.finditer(text):
            add(target, match.group(), "色号改写成颜色名称。")
        for match in _MEASUREMENT.finditer(text):
            add(target, match.group(), "数值改写成相对比例或删去。")
        for word in _REVIEW_WORDING:
            if word in text:
                add(target, word, "素材描述不写审图或测量条件。")

    scan("visualGuide", art.get("visualGuide", ""))
    names = [role["name"] for role in plan.get("characters", ()) if role.get("name")]
    for asset in art.get("assets", ()):
        target, description = asset.get("assetKey", ""), asset.get("description", "")
        scan(target, description)
        if asset.get("kind") == "scene":
            for name in names:
                if name in description:
                    add(target, name, "场景参考图画空场，人物站位和动作写进分镜。")
        if asset.get("kind") == "prop":
            for word in _MULTI_ANGLE:
                if word in description:
                    add(target, word, "用户未要求多角度时，道具参考图用一个能看清特征的角度。")
    for design in art.get("characterDesigns", ()):
        for field in ("ageAppearance", "face", "hair", "build", "wardrobe", "palette", "threeView"):
            scan(f"{design['characterId']}.{field}", design[field])
    return findings


def _design_ids(plan):
    return {design["name"]: design["characterId"] for design in plan["characterDesigns"]}


def _asset_identities(plan):
    return {asset["assetKey"]: (asset["kind"], asset["title"], asset.get("characterId"))
            for asset in plan["assets"]}


def _keeps_inventory(original, revised, names, missing):
    before, after = _design_ids(original), _design_ids(revised)
    assets, current = _asset_identities(original), _asset_identities(revised)
    if not missing:
        return before == after and assets == current
    if not before.items() <= after.items() or after.keys() != before.keys() | set(missing):
        return False
    if not assets.items() <= current.items():
        return False
    # Only a profile repair can add the first look for an adopted character.
    available = {after[name] for name in names} - {owner for _, _, owner in assets.values()}
    for key in current.keys() - assets.keys():
        kind, _, owner = current[key]
        if kind != "character" or owner not in available:
            return False
        available.remove(owner)
    return True


def visual_step(results, inputs):
    try:
        return _visual_step(results, inputs)
    except ValidationError:
        return Failed("invalid_series_art", "全剧视觉规划缺少有效的人物档案或素材归属。")


def _visual_step(results, inputs):
    plan = inputs.get("plan", {})
    names = [person["name"] for person in plan.get("characters", ())]
    if "art" not in results:
        return AgentStep(
            "art", "art_director", ART_PLAN_V2,
            _prompt("交付完整全剧视觉规划。按 characterNames 逐名填写 characterDesigns，原样保留姓名，"
                    "每人使用不同的 characterId。同貌角色分别建档，按采用稿保持外观一致。"
                    "为出镜人物在 assets 中列出人物造型，kind 为 character，characterId 对应本人档案。",
                    characterNames=names),
        )

    art = validated(SeriesVisualPlanData, results["art"]["data"])
    designs = _design_ids(art)
    missing = [name for name in names if name not in designs]
    if "art-revise" in results:
        revised = validated(SeriesVisualPlanData, results["art-revise"]["data"])
        revised_ids = _design_ids(revised)
        absent = [name for name in names if name not in revised_ids]
        if absent:
            return Failed("invalid_series_art", "全剧视觉规划修订稿仍缺少人物档案：" + "、".join(absent))
        if not _keeps_inventory(art, revised, names, missing):
            return Failed("series_art_revision_inventory_changed", "美术返工改变了已规划的素材清单。")
        return Completed(revised)

    findings = art_plan_findings(inputs["idea"], plan, art)
    if not findings and not missing:
        return Completed(art)
    turn = results["art"]["turnNo"]
    instruction = "根据 draftTurn 和 findings 定向改写，保留已有角色、素材标识和归属，交付完整视觉规划。"
    feedback = {"draftTurn": turn, "findings": findings}
    if missing:
        instruction += ("逐名补齐 missingCharacters 中的人物档案，姓名照录，使用新的唯一 characterId。"
                        "同貌角色分别建档并保持外观一致。仅可为采用稿中尚无造型的出镜角色各补一项"
                        "kind 为 character 的人物素材，使用该角色的 characterId。")
        feedback.update(missingCharacters=missing, characterNames=names)
    return AgentStep("art-revise", "art_director", ART_PLAN_V2, _prompt(instruction, **feedback), (turn,))
