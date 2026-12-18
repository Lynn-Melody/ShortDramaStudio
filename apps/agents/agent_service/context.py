"""Select immutable conversation context and compact ended turns within a model budget."""

import hashlib
import json

from .models import Summary


TEMPLATE_VERSION = 1
RECENT_TURNS = 2
SUMMARY_INSTRUCTION = (
    "Summarize the supplied older turns as items. Give each item a status "
    "(adopted, draft, rejected or pending), text, and non-empty sourceTurns. "
    "Quote exact lines when their wording matters and cite only supplied turn numbers."
)
SUMMARY_SCHEMA = {
    "type": "object", "required": ["items"], "additionalProperties": False,
    "properties": {"items": {"type": "array", "items": {
        "type": "object", "required": ["status", "text", "sourceTurns"], "additionalProperties": False,
        "properties": {
            "status": {"enum": ["adopted", "draft", "rejected", "pending"]},
            "text": {"type": "string", "minLength": 1},
            "sourceTurns": {"type": "array", "minItems": 1, "uniqueItems": True, "items": {"type": "integer"}},
        },
    }}},
}


class ContextLimit(Exception):
    pass


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _fits(value, model):
    # Conservative serialized UTF-8 byte budget for text adapters, including framing.
    return len(_json(value).encode()) + 32 <= model["contextLimit"] - model["outputLimit"]


def plan(run):
    snapshot = run.snapshot
    model = snapshot["model"]
    history = [
        {"turnNo": row.turn_no, "prompt": row.snapshot["prompt"], "reply": row.reply, "error": row.error}
        for row in run.session.runs.filter(turn_no__lt=run.turn_no).order_by("turn_no")
    ]
    required_turns = set(snapshot["preserveTurns"])
    pinned = [row for row in history if row["turnNo"] in required_turns]
    base = {
        "systemPrompt": snapshot["systemPrompt"], "fixedInput": snapshot["fixedInput"],
        "inputRefs": snapshot["inputRefs"], "prompt": snapshot["prompt"], "role": snapshot["role"],
        "schema": snapshot["schema"], "history": [], "summary": None,
    }
    if not _fits({**base, "history": pinned}, model):
        raise ContextLimit
    if _fits(full := {**base, "history": history}, model):
        return full, None

    required_turns.update(row["turnNo"] for row in history[-RECENT_TURNS:])
    recent = [row for row in history if row["turnNo"] in required_turns]
    if not _fits({**base, "history": recent}, model):
        if snapshot["role"] not in ("director", "storyboard_director", "video_producer"):
            raise ContextLimit
        # Published shot workflows receive their authoritative inputs again. Compact unpinned drafts.
        required_turns = set(snapshot["preserveTurns"])
        recent = pinned
    older = [row for row in history if row["turnNo"] not in required_turns]
    fallback = {**base, "history": recent}
    fallback_history = recent[:]
    for row in reversed(older):
        window = sorted([row, *fallback_history], key=lambda turn: turn["turnNo"])
        if not _fits({**base, "history": window}, model):
            break
        fallback_history = window
    fallback["history"] = fallback_history
    if not older:
        return fallback, None

    prior = Summary.objects.filter(session=run.session, through_turn__lte=older[-1]["turnNo"],
                                   model_key=model["id"], template_version=TEMPLATE_VERSION).order_by("-through_turn")
    older_numbers = {row["turnNo"] for row in older}
    reusable = next((summary for summary in prior if set(summary.source_turns) <= older_numbers), None)
    inherited = reusable.source_turns if reusable else []
    remaining = [row for row in older if row["turnNo"] not in inherited]
    reused = {**base, "history": recent, "summary": json.loads(reusable.text) if reusable else None}
    fallback_reused = _fits(reused, model) and reusable is not None
    if fallback_reused:
        fallback = reused
    if not remaining:
        return fallback, None

    summary = {"prompt": SUMMARY_INSTRUCTION, "schema": SUMMARY_SCHEMA, "history": [],
               "summary": json.loads(reusable.text) if reusable else None}
    for row in remaining:
        candidate = {**summary, "history": [*summary["history"], row]}
        if not _fits(candidate, model):
            break
        summary = candidate
    sources = sorted([*inherited, *(row["turnNo"] for row in summary["history"])])
    if not summary["history"]:
        return fallback, None
    return fallback, {"payload": summary, "sources": sources, "answer": {**base, "history": recent}}


def with_summary(run, fallback, request, attempt):
    if not attempt.response or attempt.manifest["sourceTurns"] != request["sources"]:
        return fallback
    value = attempt.response
    sources = request["sources"]
    if any(set(item["sourceTurns"]) - set(sources) for item in value["items"]):
        return fallback
    answer = {**request["answer"], "summary": value}
    if not _fits(answer, run.snapshot["model"]):
        return fallback
    Summary.objects.get_or_create(
        session=run.session, through_turn=max(sources), model_key=run.snapshot["model"]["id"],
        template_version=TEMPLATE_VERSION, defaults={"source_turns": sources, "text": _json(value)},
    )
    return answer


def format_repair_payload(run, raw, detail):
    """Ask for a lossless split without sending any history, media or input references."""
    payload = {
        "role": run.snapshot["role"], "schema": run.snapshot["schema"],
        "systemPrompt": "仅把过长的 checks 在现有标点处分成多个可单独核对的条目，每项不超过契约长度。保留标点，逐项拼接必须逐字等于原文。其他字段完全照录。",
        "prompt": f"根据输出契约拆分过长的核对条目。{detail}",
        "fixedInput": {"previousAnswer": raw}, "history": [], "summary": None, "inputRefs": [],
    }
    return payload if _fits(payload, run.snapshot["model"]) else None


def manifest(run, payload, phase, summary=None):
    snapshot = run.snapshot
    used_summary = payload.get("summary")
    return {
        "phase": phase, "configVersion": snapshot["configVersion"], "modelId": snapshot["model"]["id"],
        "productionPromptVersion": snapshot["productionPromptVersion"],
        "inputRefs": payload.get("inputRefs", snapshot["inputRefs"]), "historyTurns": [row["turnNo"] for row in payload.get("history", [])],
        "summarySourceTurns": sorted({
            turn for item in (payload.get("summary") or {}).get("items", []) for turn in item["sourceTurns"]
        }),
        **({"summaryDigest": hashlib.sha256(_json(used_summary).encode()).hexdigest(),
            "summaryTemplateVersion": TEMPLATE_VERSION} if used_summary else {}),
        **({"templateVersion": TEMPLATE_VERSION, "sourceTurns": summary["sources"]} if summary else {}),
    }
