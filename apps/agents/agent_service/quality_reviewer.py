"""Internal prompt and image checks. Final-cut quality review is not implemented."""

from .production_rules import PRODUCTION_RULES


PROMPT_VERSION = "image-review-v1"
PROMPTS = """## 关键素材提示词审核

对照原始 Idea、素材用途和已采用的美术规划，只审核本轮 draft 的提示词和验收项。核对画风、对象、视图、原始 Idea 指定的特征、各视图与正面或主视角的一致性。验收项须能从目标景别的静态图观察，并且对应提示词原文。普通纹理、可选角度和措辞偏好不要求返工。删去无法看图确认的精确数值、推论和跨视图精确比对要求。

有明确可修正的问题时返回 revise。每项在 quote 逐字引用对应视图的提示词或验收项，缺项引用最相关的描述，在 change 写具体改法，最多三项。改法限于删减、放宽或补回原始 Idea 要求。复审只核对上轮未落实项和本次新增的问题，等义改动视为落实。成图返修时只用 imageReviewIssues 判断改稿是否针对缺陷，不增设验收条件。

只有原始 Idea 和美术规划对同一身份特征要求矛盾且无法同时满足时返回 upstream_conflict，说明冲突依据。以 Idea 为准改好后应予通过。符合要求时返回 pass 和空意见。"""

IMAGES = """## 独立成图审核

以实际候选图、已采用的要求和参考图为依据，按目标景别评估对剧情动作、主体辨认、连续性和用户明确要求的影响。微小磨损、精确尺寸或色值不作为返工依据。每条意见的 view 仅取 imageReviewViews 允许的值，确实影响全部视图时才使用 all。

可以定向修改时返回 revise，注明视图、画面位置、可观察证据和验收条件。关键细节无法辨认且没有可靠修改方向时返回 manual 并写明依据。符合要求时返回 pass 和空意见。"""

STEPS = {
    "asset-prompt-review-v2": PROMPTS,
    "global-image-review-v2": IMAGES + """

逐条核对 imageReviewChecks。按已审提示词核对画风。拼版核对跨视图一致性，细节优先看对应视图原图。人物检查正侧背方向、比例和造型，场景检查出入口和陈设相对位置，道具检查辨识特征。criterion 逐字引用本视图未满足的验收项或本轮允许的明显缺陷名称，验收条件沿用清单，避免加严。""",
    "shot-image-review-v1": IMAGES + """

对照固定分镜、首帧设计与实际引用的素材，核对机位、人物造型和站位、道具状态与动作起点。""",
}


def system_prompt(step_version):
    if instruction := STEPS.get(step_version):
        return "\n\n".join((PRODUCTION_RULES, instruction))
    return None
