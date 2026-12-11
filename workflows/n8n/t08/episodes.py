"""Structured production after series planning."""

from graph import Graph, failed, first
from series_plan import (
    ASSET_KEY, REVIEW, REVIEW_V2, REVISION_PROMPT, TEXT, TITLE, VISUAL_ASSET_V2,
    data, items, prompt, record, reviewed_draft,
)

IDENTIFIER = {"type": "string", "maxLength": 100, "pattern": r"^[a-zA-Z0-9][a-zA-Z0-9_.:-]*$"}
ASSET = record(assetKey=ASSET_KEY, kind={"enum": ["character", "scene", "prop"]},
               title=TITLE, description=TEXT)
ASSET_V2 = {
    **ASSET,
    "properties": {**ASSET["properties"], "reverseViewPrompt": TEXT},
    "if": {"properties": {"kind": {"const": "scene"}}},
    "else": {"not": {"required": ["reverseViewPrompt"]}},
}
SCRIPT = record(script=TEXT)
SCRIPT_WITH_HANDOFF = record(script=TEXT, nextEpisodeHandoff={"type": "string", "maxLength": 2000})
RETAIN_SCRIPT = record(action={"const": "retain"}, rationale=TEXT)
SCRIPT_REVISION = {"type": "object", "oneOf": [
    RETAIN_SCRIPT,
    record(action={"const": "revise"}, rationale=TEXT, draft=SCRIPT),
]}
SCRIPT_REVISION_WITH_HANDOFF = {"type": "object", "oneOf": [
    RETAIN_SCRIPT,
    record(action={"const": "revise"}, rationale=TEXT, draft=SCRIPT_WITH_HANDOFF),
]}
SHOT = record(
    sceneId=ASSET_KEY, description=TEXT,
    estimatedDurationMs={"type": "integer", "minimum": 1, "maximum": 86_400_000},
    assetKeys={**items(ASSET_KEY), "uniqueItems": True},
    dialogue=items(record(lineId=IDENTIFIER, speaker=TITLE, text=TEXT,
                          delivery={"enum": ["lip_sync", "voiceover", "in_world"]})),
    sound=items(record(cueId=IDENTIFIER, description=TEXT)),
)
BREAKDOWN = record(shots=items(SHOT, 1), assets=items(ASSET))
SHOT_V2 = {**SHOT, "required": [*SHOT["required"], "transition"], "properties": {
    **SHOT["properties"], "transition": {"enum": ["cut", "continue"]},
    "sourceOutMs": {"type": "integer", "minimum": 1, "maximum": 86_400_000},
}, "if": {"properties": {"transition": {"const": "cut"}}}, "then": {"not": {"required": ["sourceOutMs"]}}}
BREAKDOWN_V2 = record(shots=items(SHOT_V2, 1), assets=items(ASSET_V2))
SHOT_V4 = {
    **SHOT_V2,
    "required": [*SHOT_V2["required"], "sourceParagraphs"],
    "properties": {
        **SHOT_V2["properties"],
        "sourceParagraphs": {**items({"type": "integer", "minimum": 1, "maximum": 2_147_483_647}, 1),
                             "uniqueItems": True},
    },
}
ROLE_VERSIONS = {
    "screenwriter": {
        "episode-script-draft-v1": SCRIPT,
        "episode-script-revision-v1": SCRIPT_REVISION,
        "episode-script-draft-v2": SCRIPT_WITH_HANDOFF,
        "episode-script-revision-v2": SCRIPT_REVISION_WITH_HANDOFF,
    },
    "script_reviewer": {
        "episode-script-review-v1": REVIEW, "episode-script-review-v2": REVIEW, "episode-script-review-v3": REVIEW_V2,
    },
    "director": {
        "episode-breakdown-v1": BREAKDOWN, "episode-breakdown-v2": BREAKDOWN_V2,
        "episode-breakdown-v3": record(shots=items(SHOT_V2, 1), assets=items(VISUAL_ASSET_V2)),
        "episode-breakdown-v4": record(shots=items(SHOT_V4, 1), assets=items(VISUAL_ASSET_V2)),
    },
}



def episode_script(agent_ids=None):
    graph = Graph("episode_script", "T08 分集剧本")
    entry = graph.dispatch(agent_ids or {"writer": "", "reviewer": ""})
    adopted = reviewed_draft(
        graph, entry, "episode-script",
        "依据平台固定的分集大纲、全剧设定、人物、素材和上一集承接要点 previousEpisodeHandoff（如有），"
        "返回本集分场正文 script 与下集承接要点 nextEpisodeHandoff。简要交代本集结束时需要承接的人物状态及知情范围、"
        "关键道具归属与未解伏笔。只写剧本已经建立的事实，无需承接时返回空字符串。",
        "依据平台固定的分集大纲、全剧设定、人物、素材和上一集承接要点 previousEpisodeHandoff（如有），"
        "审核分集剧本及同一稿的 nextEpisodeHandoff。核对本集承接和下集要点，"
        "将矛盾或遗漏的必需承接事实列为必改项。",
        review_version="episode-script-review-v3", version="v2",
        revision_instruction=REVISION_PROMPT + "返工时参考平台固定的 previousEpisodeHandoff（如有），"
        "提交与改稿对应的 nextEpisodeHandoff。",
    )
    graph.complete(adopted, "组装分集剧本结果", "$input.first().json", (3300, 400))
    next(node for node in graph.nodes if node["name"] == graph.result)["position"] = [3520, 650]
    return graph.export()


def episode_breakdown(agent_ids=None):
    graph = Graph("episode_breakdown", "T08 分集剧本结构化")
    entry = graph.dispatch(agent_ids or {"director": ""})
    result = graph.agent(
        entry, name="导演分镜", role="director", version="episode-breakdown-v2",
        key="episode-breakdown.plan", agent="director", x=880, y=0,
        prompt=prompt("将平台固定的分集剧本按顺序拆成 shots。沿用已有素材的 assetKey，"
                      "只在 assets 声明本集新增素材。sceneId 必须指向场景素材。"
                      "人物出现需要单独保留的新造型时，为该造型分配新 assetKey。"
                      "若新增场景的剧情必用区域在全貌中被遮挡，可用 reverseViewPrompt 写明需要补拍的方向与区域。"
                      "填写 estimatedDurationMs、assetKeys、dialogue 和 sound。"
                      "同镜的 lineId 与 cueId 在各自列表中唯一。"
                      "第一镜和普通切镜填 transition=cut。仅当同一条连续镜头拆段、需要从上一段实际画面接拍时填 continue。"
                      "同场景也默认 cut。sourceOutMs 只能由明确的剪辑出点指定；常规续拍省略它。"),
    )
    validated = graph.code("核对分镜的素材引用", f"""
const input = {first('Accept')}.input;
const breakdown = {data(result)};
const assets = new Map(input.assets.map(asset => [asset.assetKey, asset.kind]));
let valid = breakdown.shots[0].transition === 'cut';
for (const asset of breakdown.assets) {{
  if (assets.has(asset.assetKey)) valid = false;
  assets.set(asset.assetKey, asset.kind);
}}
for (const shot of breakdown.shots) {{
  if (assets.get(shot.sceneId) !== 'scene' || shot.assetKeys.some(key => !assets.has(key))) valid = false;
  if (new Set(shot.dialogue.map(line => line.lineId)).size !== shot.dialogue.length) valid = false;
  if (new Set(shot.sound.map(cue => cue.cueId)).size !== shot.sound.length) valid = false;
}}
return [{{ json: {{ valid, breakdown }} }}];
""", (2420, 0))
    valid = graph.check("分镜与素材引用有效", "$json.valid === true", (2640, 0))
    bad = graph.code("分镜退回", failed("invalid_breakdown", "The breakdown contains invalid or duplicate references."),
                     (2860, 180))
    graph.chain(result, validated, valid)
    graph.connect(valid, bad, 1)
    graph.connect(bad, graph.result)
    graph.complete(valid, "组装分镜结果", "$input.first().json.breakdown", (2860, 0))
    next(node for node in graph.nodes if node["name"] == graph.result)["position"] = [3080, 0]
    return graph.export()
