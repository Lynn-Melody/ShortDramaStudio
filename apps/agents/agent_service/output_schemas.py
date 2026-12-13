"""Code-owned output contracts for the native production steps."""

import json
from pathlib import Path


TEXT = {"type": "string", "minLength": 1, "pattern": r"\S"}
TITLE = {**TEXT, "maxLength": 200}
ASSET_KEY = {"type": "string", "maxLength": 100, "pattern": r"^(?!production:)[a-zA-Z0-9][a-zA-Z0-9_.:-]*$"}


def record(**properties):
    return {"type": "object", "additionalProperties": False,
            "required": list(properties), "properties": properties}


def items(schema, minimum=0):
    return {"type": "array", "items": schema, "minItems": minimum}


CHARACTER_PROFILE = record(name=TITLE, profile=TEXT)
CHARACTER_PROFILE["properties"]["voiceDescription"] = {**TEXT, "minLength": 20, "maxLength": 1000}

DRAFT = record(
    title=TITLE, world=TEXT, characters=items(CHARACTER_PROFILE),
    episodes=items(record(title=TITLE, outline=TEXT), 1),
)
REVIEW_V2 = json.loads((Path(__file__).resolve().parents[3] / "contracts/script-review-v2.schema.json").read_text(encoding="utf-8"))
REVISION = {"type": "object", "oneOf": [
    record(action={"const": "retain"}, rationale=TEXT),
    record(action={"const": "revise"}, rationale=TEXT, draft=DRAFT),
]}
ART = record(visualGuide=TEXT, assets=items(record(
    assetKey=ASSET_KEY, kind={"enum": ["character", "scene", "prop"]}, title=TITLE, description=TEXT,
)))
ART["properties"]["assets"]["items"]["properties"]["reverseViewPrompt"] = TEXT
CHARACTER_ID = {**ASSET_KEY, "pattern": r"^[a-zA-Z0-9][a-zA-Z0-9_.:-]*$"}
CHARACTER_DESIGN = record(
    characterId=CHARACTER_ID, name=TITLE, ageAppearance=TEXT, face=TEXT, hair=TEXT, build=TEXT,
    wardrobe=TEXT, palette=TEXT, threeView=TEXT, expressions=items(TEXT, 1), poses=items(TEXT, 1),
)
VISUAL_ASSET_V2 = {
    **ART["properties"]["assets"]["items"],
    "properties": {**ART["properties"]["assets"]["items"]["properties"], "characterId": CHARACTER_ID},
    "allOf": [
        {"if": {"properties": {"kind": {"const": "character"}}},
         "then": {"required": ["characterId"]}, "else": {"not": {"required": ["characterId"]}}},
        {"if": {"properties": {"kind": {"const": "scene"}}}, "else": {"not": {"required": ["reverseViewPrompt"]}}},
    ],
}
ART_V2 = record(visualGuide=TEXT, characterDesigns=items(CHARACTER_DESIGN), assets=items(VISUAL_ASSET_V2))

IDENTIFIER = {"type": "string", "maxLength": 100, "pattern": r"^[a-zA-Z0-9][a-zA-Z0-9_.:-]*$"}
SCRIPT_WITH_HANDOFF = record(script=TEXT, nextEpisodeHandoff={"type": "string", "maxLength": 2000})
RETAIN_SCRIPT = record(action={"const": "retain"}, rationale=TEXT)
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
SHOT_V2 = {**SHOT, "required": [*SHOT["required"], "transition"], "properties": {
    **SHOT["properties"], "transition": {"enum": ["cut", "continue"]},
    "sourceOutMs": {"type": "integer", "minimum": 1, "maximum": 86_400_000},
}, "if": {"properties": {"transition": {"const": "cut"}}}, "then": {"not": {"required": ["sourceOutMs"]}}}
SHOT_V4 = {
    **SHOT_V2,
    "required": [*SHOT_V2["required"], "sourceParagraphs"],
    "properties": {
        **SHOT_V2["properties"],
        "sourceParagraphs": {**items({"type": "integer", "minimum": 1, "maximum": 2_147_483_647}, 1),
                             "uniqueItems": True},
    },
}
ASSET_VIEWS = ["front", "side", "back", "overview", "reverse", "prop"]
ASSET_PROMPT_TEXT = {**TEXT, "maxLength": 2000}
ASSET_PROMPT_CHECKS = {**items({**TEXT, "maxLength": 240}, 1), "maxItems": 6}
ART_ASSET_PROMPT_VIEW = record(
    view={"enum": ASSET_VIEWS}, prompt=ASSET_PROMPT_TEXT, checks={**ASSET_PROMPT_CHECKS, "minItems": 0},
    baseView={"enum": ["none", "front", "overview"]},
)
ART_ASSET_PROMPT_VIEW["properties"]["referenceVersionId"] = {"type": "string", "format": "uuid"}
ART_ASSET_PROMPT = record(views={**items(ART_ASSET_PROMPT_VIEW, 1), "maxItems": 3})
ASSET_PROMPT_REVIEW_EVIDENCE = record(
    view={"enum": ASSET_VIEWS}, quote=ASSET_PROMPT_TEXT, change={**TEXT, "maxLength": 600},
)
ASSET_PROMPT_REVIEW_V2 = {"type": "object", "oneOf": [
    record(decision={"const": "pass"}, issues={"const": []}),
    record(decision={"enum": ["revise", "upstream_conflict"]},
           issues={**items(ASSET_PROMPT_REVIEW_EVIDENCE, 1), "maxItems": 6}),
]}

SHOT_DESIGN = record(
    prompt={**TEXT, "maxLength": 10000},
    references={**items(record(assetKey=TEXT, versionId={"type": "string", "format": "uuid"},
                               view={"enum": ["whole", "front", "side", "back"]})), "maxItems": 9},
    shotSize={**TEXT, "maxLength": 200}, cameraAngle={**TEXT, "maxLength": 300},
    **{key: {**TEXT, "maxLength": 1000} for key in (
        "blocking", "action", "expression", "background", "lightingMood", "cameraMovement",
        "continuityIn", "continuityOut",
    )},
    videoPrompt={**TEXT, "maxLength": 10000},
)


def image_review(views, *, cited=False):
    fields = {"criterion": {**TEXT, "maxLength": 240}} if cited else {}
    issue = record(
        view={"enum": views}, **fields, location={**TEXT, "maxLength": 250}, evidence={**TEXT, "maxLength": 600},
        acceptance={**TEXT, "maxLength": 600},
    )
    return {"type": "object", "oneOf": [
        record(decision={"const": "pass"}, issues={"const": []}),
        record(decision={"const": "revise"}, issues={**items(issue, 1), "maxItems": 8}),
        record(decision={"const": "manual"}, issues={**items(issue, 1), "maxItems": 8}),
    ]}


VIDEO_NOTE = {**TEXT, "maxLength": 1200}
VIDEO_BLOCK = record(
    decision={"const": "block"}, owner={"enum": ["image_producer", "storyboard_director", "director",
                                                 "sound_director", "manual"]}, evidence=VIDEO_NOTE,
)


ROLE_VERSIONS = {
    "screenwriter": {
        "series-plan-draft-v1": DRAFT, "series-plan-revision-v1": REVISION,
        "episode-script-draft-v2": SCRIPT_WITH_HANDOFF, "episode-script-revision-v2": SCRIPT_REVISION_WITH_HANDOFF,
    },
    "script_reviewer": {"series-plan-review-v2": REVIEW_V2, "episode-script-review-v3": REVIEW_V2},
    "art_director": {"series-plan-art-v2": ART_V2, "art-asset-prompt-v1": ART_ASSET_PROMPT},
    "director": {"episode-breakdown-v4": record(shots=items(SHOT_V4, 1), assets=items(VISUAL_ASSET_V2))},
    "storyboard_director": {"shot-design-v1": SHOT_DESIGN},
    "image_prompt_reviewer": {"asset-prompt-review-v2": ASSET_PROMPT_REVIEW_V2},
    "image_reviewer": {
        "global-image-review-v2": image_review([*ASSET_VIEWS, "all"], cited=True),
        "shot-image-review-v1": image_review(["frame", "all"]),
    },
    "image_producer": {
        "image-production-check-v1": record(
            outcome={"enum": ["consistent", "issues", "uncertain"]},
            findings={**items({**TEXT, "maxLength": 400}), "maxItems": 5},
        ),
    },
    "video_producer": {
        "video-production-plan-v1": {"type": "object", "oneOf": [
            record(decision={"const": "produce"}, instructions=VIDEO_NOTE), VIDEO_BLOCK,
        ]},
        "video-production-check-v1": {"type": "object", "oneOf": [
            record(decision={"const": "pass"}),
            record(decision={"const": "repair"}, evidence=VIDEO_NOTE, instructions=VIDEO_NOTE), VIDEO_BLOCK,
        ]},
    },
}
