"""Ask the director to break the adopted episode script into shots."""

from contracts.production_v1 import SOURCED_BREAKDOWN
from scheduler.tasks import Completed

from .series_plan_workflow import AgentStep


def episode_breakdown_step(results, *, visual_designs=False, version=None):
    if "plan" in results:
        return Completed({"data": results["plan"]["data"], "outputs": []})
    return AgentStep(
        "plan", "director", "director", version or ("episode-breakdown-v3" if visual_designs else "episode-breakdown-v2"),
        "根据固定的采用剧本、视觉规范和素材，按演出顺序拆成 shots。"
        "每镜 description 写清动作从什么画面开始、主要可见动作和结束状态。"
        "每镜 estimatedDurationMs 不得超过固定输入 maxShotDurationMs。"
        "预计超限就在原台词的自然停顿或动作落定处拆分，再逐镜估时。"
        "每镜填写 sceneId、assetKeys、dialogue、sound 和 transition。"
        "第一镜和普通切镜填 cut，只有从上一段实际画面接拍时填 continue。"
        "需要从上一镜较早剪辑点接拍时填写 sourceOutMs，保留上一镜的对白。"
        "沿用已有素材的 assetKey，在 assets 中只列本集必须新增的素材。"
        "人物出现需要单独保留的新造型时，为该造型分配新 assetKey。"
        "若新增场景的剧情必用区域在全貌中被遮挡，可用 reverseViewPrompt 写明需要补拍的方向与区域。"
        + ("新增人物素材必须填写 characterId。已有角色的新造型沿用该人物在固定 characterDesigns 或 assets 中的 ID，"
           "本集首次出现的人物分配独立 ID，同一人物的不同造型使用同一 ID。" if visual_designs else "")
        + (" 每镜填写 sourceParagraphs，引用固定 scriptParagraphs 的 number，按原顺序列出本镜所依据的段落。"
           "所有对白原文必须出自本镜所列的段落。" if version == SOURCED_BREAKDOWN else ""),
    )
