"""Versioned management operations and ordered, read-only history."""

from django.db import transaction
from django.db.models import Exists, F, OuterRef, Subquery
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError

from contracts.agent_management_v1 import POSITIONS
from studio.pagination import Key, paginate

from . import registry
from .errors import conflict
from .models import ACTIVE, Agent, AgentConfig, Run, Session


DESCRIPTIONS = {
    "screenwriter": "规划全剧故事、人物、大纲，撰写分集剧本和承接要点，按审核意见定向改稿。",
    "script_reviewer": "审核全剧故事和分集剧本，给出有原文依据的修改意见并复审。",
    "art_director": "制定视觉规范和角色档案，设计关键素材的多视图提示词、参考图用法和验收项。",
    "director": "依据采用剧本拆镜，标记段落出处、台词、时长、转场和补制素材。",
    "storyboard_director": "设计单镜构图、首帧、表演、运镜和前后镜承接，按审核意见修订。",
    "image_producer": "配合图片生成工具制作素材和首帧，核对候选图与设计、参考图的一致性。",
    "video_producer": "根据首帧或交接帧和分镜编制执行指令。项目开启自检时，检查带声视频，定位缺陷和返工范围。",
    "sound_director": "独立配音和音效制作尚未开放。当前粗剪使用视频原声。",
    "quality_reviewer": "负责素材提示词和候选图片的独立审核。成片质量审核尚未开放。",
}


CREATED_KEYS = (Key("created_at", "datetime", True), Key("id", "uuid", True))
SESSION_KEYS = (Key("last_activity", "datetime", True), Key("id", "uuid", True))
TURN_KEYS = (Key("turn_no", "int", True),)


def current_config(agent):
    return AgentConfig.objects.get(agent=agent, version=agent.config_version)


def agent_summary(agent, config, models):
    model = models.get(config.model_key)
    usable = registry.supports(agent.role, model)
    return {
        "id": agent.id, "name": POSITIONS[agent.role], "role": agent.role,
        "description": DESCRIPTIONS[agent.role], "implemented": agent.role not in ("sound_director", "quality_reviewer"),
        "modelId": config.model_key if usable else "", "modelName": model["name"] if usable else "",
        "status": "started" if agent.started and usable else "stopped", "configVersion": config.version,
    }


def agent_detail(agent):
    return agent_summary(agent, current_config(agent), registry.models())


def agents(query):
    rows, cursor = paginate(Agent.objects.all(), CREATED_KEYS, context="agents", **query)
    versions = AgentConfig.objects.filter(agent__in=rows, version=F("agent__config_version"))
    by_id = {version.agent_id: version for version in versions}
    models = registry.models()
    return {"items": [agent_summary(row, by_id[row.id], models) for row in rows], "nextCursor": cursor}


@transaction.atomic
def save_agent(agent_id, data):
    agent = get_object_or_404(Agent.objects.select_for_update(), pk=agent_id)
    if data["configVersion"] != agent.config_version:
        raise conflict("stale_version", "岗位配置已更新，请刷新后重试。")
    model = registry.models().get(data["modelId"])
    if model is None:
        raise ValidationError({"modelId": ["请选择已配置的模型。"]})
    if not registry.supports(agent.role, model):
        media = "视频" if registry.required_media(agent.role) == "video" else "图片"
        raise ValidationError({"modelId": [f"该岗位需要支持{media}输入的模型。"]})
    agent.config_version += 1
    AgentConfig.objects.create(agent=agent, version=agent.config_version, model_key=model["id"])
    agent.save(update_fields=["config_version"])
    return agent_detail(agent)


@transaction.atomic
def set_started(agent_id, started):
    agent = get_object_or_404(Agent.objects.select_for_update(), pk=agent_id)
    if started:
        if agent.role == "sound_director":
            raise conflict("position_unavailable", "独立配音和音效制作尚未开放。")
        if not registry.supports(agent.role, registry.models().get(current_config(agent).model_key)):
            raise conflict("agent_model_unavailable", "请先为该岗位选择可用且具备所需输入能力的模型。")
    if agent.started != started:
        agent.started = started
        agent.save(update_fields=["started"])
    return agent_detail(agent)


def sessions(agent_id, query):
    get_object_or_404(Agent, pk=agent_id)
    runs = Run.objects.filter(session_id=OuterRef("pk"))
    rows, cursor = paginate(
        Session.objects.filter(agent_id=agent_id).annotate(
            processing=Exists(runs.filter(status__in=ACTIVE)),
            latest_status=Subquery(runs.order_by("-turn_no").values("status")[:1]),
        ),
        SESSION_KEYS, context=["sessions", str(agent_id)], **query,
    )
    return {
        "items": [
            {"id": row.id, "name": row.name, "lastActivityAt": row.last_activity,
             "status": "processing" if row.processing else row.latest_status}
            for row in rows
        ],
        "nextCursor": cursor,
    }


def turns(agent_id, session_id, query):
    session = get_object_or_404(Session, pk=session_id, agent_id=agent_id)
    runs = session.runs.all()
    limit = query["limit"]
    after = query.get("afterTurn")
    start = query.get("fromTurn")
    more = False
    if after is not None or start is not None:
        runs = runs.filter(turn_no__gte=after + 1 if after is not None else start)
        rows = list(runs.order_by("turn_no")[:limit + 1])
        more = len(rows) > limit
        rows, cursor = rows[:limit], None
    else:
        rows, cursor = paginate(runs, TURN_KEYS, context=["turns", str(session_id)], limit=limit,
                                cursor=query.get("cursor"))
        rows.reverse()
    return {
        "items": [
            {"id": run.turn_id, "runId": run.id, "turnNo": run.turn_no, "status": run.status,
             "prompt": run.snapshot["prompt"], "reply": run.reply, "error": run.error,
             "inputRefs": run.snapshot["inputRefs"], "createdAt": run.created_at, "finishedAt": run.finished_at}
            for run in rows
        ],
        "nextCursor": cursor, "hasMoreAfter": more,
    }
