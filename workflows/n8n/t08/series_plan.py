"""Series planning steps, Agent schemas and fixed local responses."""

from graph import Graph, failed, first

TEXT = {"type": "string", "minLength": 1, "pattern": r"\S"}
TITLE = {**TEXT, "maxLength": 200}
ASSET_KEY = {"type": "string", "maxLength": 100, "pattern": r"^(?!production:)[a-zA-Z0-9][a-zA-Z0-9_.:-]*$"}


def record(**properties):
    return {"type": "object", "additionalProperties": False,
            "required": list(properties), "properties": properties}


def items(schema, minimum=0):
    return {"type": "array", "items": schema, "minItems": minimum}


DRAFT = record(
    title=TITLE, world=TEXT, characters=items(record(name=TITLE, profile=TEXT)),
    episodes=items(record(title=TITLE, outline=TEXT), 1),
)
ISSUE = record(location=TEXT, evidence=TEXT, impact=TEXT, acceptance=TEXT)
REVIEW = {"type": "object", "oneOf": [
    record(decision={"const": "通过"}, suggestions={"const": []}, requiredChanges={"const": []}),
    record(decision={"const": "建议修改"}, suggestions=items(ISSUE, 1), requiredChanges={"const": []}),
    record(decision={"const": "定向返工"}, suggestions=items(ISSUE), requiredChanges=items(ISSUE, 1)),
]}


def review_issue(severity):
    return record(
        location=TEXT, description=TEXT, severity={"const": severity}, evidence=TEXT,
        impact=TEXT, suggestion=TEXT, acceptance=TEXT, afterExample=TEXT,
    )


REVIEW_V2 = {"type": "object", "oneOf": [
    record(decision={"const": "PASS"}, suggestions=items(review_issue("minor")), requiredChanges={"const": []}),
    record(decision={"const": "REVISE"}, suggestions=items(review_issue("minor")),
           requiredChanges=items(review_issue("major"), 1)),
    record(decision={"const": "REJECT"}, suggestions=items(review_issue("minor")),
           requiredChanges=items(review_issue("critical"), 1)),
]}
REVISION = {"type": "object", "oneOf": [
    record(action={"const": "retain"}, rationale=TEXT),
    record(action={"const": "revise"}, rationale=TEXT, draft=DRAFT),
]}
ART = record(visualGuide=TEXT, assets=items(record(
    assetKey=ASSET_KEY, kind={"enum": ["character", "scene", "prop"]}, title=TITLE, description=TEXT,
)))

ROLE_VERSIONS = {
    "screenwriter": {"series-plan-draft-v1": DRAFT, "series-plan-revision-v1": REVISION},
    "script_reviewer": {"series-plan-review-v1": REVIEW, "series-plan-review-v2": REVIEW_V2},
    "art_director": {"series-plan-art-v1": ART},
}
AGENT_SLOTS = ("writer", "reviewer", "artDirector")

DRAFT_PROMPT = "按全剧规划岗位约定交付 title、world、characters、episodes。Idea 已在平台固定输入中。"
REVISION_PROMPT = (
    "逐条回应审核意见，在 rationale 中说明取舍。若仅有可选建议且全部保留原稿，返回 action=retain。"
    "有改动时返回 action=revise 和完整 draft。有必改项时必须提交改稿。"
)
ART_PROMPT = "结合固定 Idea 和已采用的全剧规划，交付 visualGuide 和 assets。每个 assetKey 必须唯一。"


def prompt(instruction, **context):
    import json

    return json.dumps(instruction, ensure_ascii=False) + " + '\\n' + JSON.stringify({ " + ", ".join(
        f"{name}: {value}" for name, value in context.items()
    ) + " })"


def data(node):
    return f"{first(node)}.result.data"


def reviewed_draft(graph, entry, key, draft_instruction, review_context, *, review_version):
    draft = graph.agent(entry, name="编剧初稿", role="screenwriter", version=f"{key}-draft-v1",
                        key=f"{key}.draft", agent="writer", prompt=prompt(draft_instruction), x=880, y=0)
    review = graph.agent(draft, name="剧本初审", role="script_reviewer", version=review_version,
                         key=f"{key}.review", agent="reviewer",
                         prompt=prompt(review_context, draft=data(draft)), x=880, y=400)
    approved = graph.check("初审通过", f"{data(review)}.decision === 'PASS'", (2420, 400))
    graph.connect(review, approved)
    revisable = graph.check("初审可定向返工", f"{data(review)}.decision === 'REVISE'", (2640, 600))
    graph.connect(approved, revisable, 1)
    revision = graph.agent(revisable, name="编剧返工", role="screenwriter", version=f"{key}-revision-v1",
                           key=f"{key}.revise", agent="writer",
                           preserve=f"[{first(draft)}.turnNo]",
                           prompt=prompt(REVISION_PROMPT + "以本会话 draftTurn 指定轮次的完整回复为原稿。",
                                         draftTurn=f"{first(draft)}.turnNo", review=data(review)), x=880, y=800)
    retained = graph.check("编剧保留原稿", f"{data(revision)}.action === 'retain'", (2420, 800))
    graph.connect(revision, retained)
    reviewed = graph.agent(retained, name="剧本复审", role="script_reviewer", version=review_version,
                           key=f"{key}.recheck", agent="reviewer", branch=1,
                           preserve=f"[{first(review)}.turnNo]",
                           prompt=prompt(review_context + "复核改稿及此前意见。", original=data(draft),
                                         priorReview=data(review), revision=data(revision)), x=880, y=1200)
    reapproved = graph.check("复审通过", f"{data(reviewed)}.decision === 'PASS'", (2420, 1200))
    graph.connect(reviewed, reapproved)
    recheck_rejected = graph.check("复审拒绝", f"{data(reviewed)}.decision === 'REJECT'", (2640, 1400))
    graph.connect(reapproved, recheck_rejected, 1)

    adopt_original = graph.code("采用初稿", f"return [{{ json: {data(draft)} }}];", (2860, 400))
    adopt_revision = graph.code("采用改稿", f"return [{{ json: {data(revision)}.draft }}];", (2860, 1200))
    adopted = graph.code("已采用的规划", "return $input.all();", (3080, 400))
    graph.chain(approved, adopt_original, adopted)
    graph.chain(reapproved, adopt_revision, adopted)

    limit = graph.code("返工未通过", failed("script_review_limit", "The draft still requires changes after one revision."),
                       (2860, 1000))
    graph.connect(retained, limit)
    graph.connect(recheck_rejected, limit, 1)
    graph.connect(limit, graph.result)
    rejected = graph.code("审核阻塞", failed("script_review_rejected", "Script review requires an upstream decision."),
                          (3080, 1400))
    graph.connect(revisable, rejected, 1)
    graph.connect(recheck_rejected, rejected)
    graph.connect(rejected, graph.result)

    return adopted


def build(agent_ids=None):
    graph = Graph("series_plan", "T08 全剧规划")
    entry = graph.dispatch(agent_ids or dict.fromkeys(AGENT_SLOTS, ""))
    adopted = reviewed_draft(graph, entry, "series-plan", DRAFT_PROMPT, "依据平台固定 Idea 审核全剧规划。",
                             review_version="series-plan-review-v2")
    art = graph.agent(adopted, name="美术总监", role="art_director", version="series-plan-art-v1",
                      key="series-plan.art", agent="artDirector", prompt=prompt(ART_PROMPT, plan=first(adopted)),
                      x=3300, y=400)
    graph.complete(art, "组装全剧规划结果", f"{{ ...{first(adopted)}, ...{data(art)} }}", (4840, 400))
    next(node for node in graph.nodes if node["name"] == graph.result)["position"] = [5060, 650]
    return graph.export()
