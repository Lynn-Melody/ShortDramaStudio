"""Business decisions for the managed story and visual planning phases."""

import json
import re
from dataclasses import dataclass

from rest_framework.exceptions import ValidationError

from contracts.production_v1 import ART_PLAN_V2, SeriesVisualPlanData, validated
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


ART_VERSION = "series-plan-art-v1"
# Fixed when a visual planning execution starts. Executions without it keep the unchecked hand-off.
ART_REVIEW_POLICY = "reference-lint-v1"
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


def _visual_design(data, inputs, version):
    if version != ART_PLAN_V2:
        return data
    data = validated(SeriesVisualPlanData, data)
    names = {person["name"] for person in inputs.get("plan", {}).get("characters", ())}
    if "characterDesigns" not in data or not names <= {design["name"] for design in data["characterDesigns"]}:
        raise ValidationError("Each adopted main character must have a visual design.")
    return data


def _visual_identities(plan):
    return (
        sorted((asset["assetKey"], asset["kind"], asset["title"], asset.get("characterId", ""))
               for asset in plan["assets"]),
        sorted((design["characterId"], design["name"]) for design in plan.get("characterDesigns", ())),
    )


def visual_step(results, inputs=None, policy=None, *, version=None):
    inputs = inputs or {}
    version = version or ART_VERSION
    try:
        return _visual_step(results, inputs, policy, version)
    except ValidationError:
        return Failed("invalid_series_art", "全剧视觉规划缺少有效的人物档案或素材归属。")


def _visual_step(results, inputs, policy, version):
    if "art-revise" in results:
        revised = _visual_design(results["art-revise"]["data"], inputs, version)
        original = results["art"]["data"]
        if _visual_identities(original) != _visual_identities(revised):
            return Failed("series_art_revision_inventory_changed", "美术返工改变了已规划的素材清单。")
        return Completed(revised)
    if "art" in results:
        art = _visual_design(results["art"]["data"], inputs, version)
        if policy != ART_REVIEW_POLICY or not inputs.get("idea"):
            return Completed(art)
        findings = art_plan_findings(inputs["idea"], inputs.get("plan", {}), art)
        if not findings:
            return Completed(art)
        turn = results["art"]["turnNo"]
        if version == ART_PLAN_V2:
            return AgentStep(
                "art-revise", "artDirector", "art_director", version,
                _prompt("根据 draftTurn 和 findings 定向改写，交付完整视觉规划。", draftTurn=turn, findings=findings),
                (turn,),
            )
        return AgentStep(
            "art-revise", "artDirector", "art_director", version,
            _prompt("平台检查发现以下片段会让跨镜复用的素材参考变成某一镜的规格，或无法从静态图验收。"
                    "逐条改写或删去，target 为 visualGuide 或对应 assetKey。用户在 Idea 中写明的内容已排除。"
                    "其余设计保持不变，沿用全部 assetKey、kind 和 title，交付完整的 visualGuide 和 assets。",
                    findings=findings),
            (results["art"]["turnNo"],),
        )
    if version == ART_PLAN_V2:
        return AgentStep("art", "artDirector", "art_director", version, "交付本项目的完整全剧视觉规划。")
    return AgentStep("art", "artDirector", "art_director", version,
                     "依据固定输入中的 Idea 和已采用稿 plan，交付 visualGuide 和 assets。每个 assetKey 必须唯一。")
