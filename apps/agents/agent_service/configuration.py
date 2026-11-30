"""Versioned management operations and ordered, read-only history."""

from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q, Subquery
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from studio.pagination import Key, paginate

from . import registry
from .errors import conflict
from .models import (
    ACTIVE, UNSETTLED, Agent, AgentConfig, Attempt, Mount, RequestReceipt, Run, Session, Skill, SkillVersion,
)
from .redact import redact


CREATED_KEYS = (Key("created_at", "datetime", True), Key("id", "uuid", True))
SESSION_KEYS = (Key("last_activity", "datetime", True), Key("id", "uuid", True))
TURN_KEYS = (Key("turn_no", "int", True),)


def current_config(agent):
    return AgentConfig.objects.get(agent=agent, version=agent.config_version)


def current_skills(ids, *, lock=False):
    rows = Skill.objects.filter(pk__in=ids).order_by("pk")
    if lock:
        rows = rows.select_for_update()
    versions = SkillVersion.objects.filter(skill_id__in=[row.id for row in rows], version=F("skill__version"))
    return {str(version.skill_id): version for version in versions}


def agent_summary(agent, config):
    return {
        "id": agent.id, "name": config.name, "modelId": config.model_key, "modelName": config.model_name,
        "status": "started" if agent.started else "stopped", "configVersion": config.version,
    }


def skill_summary(version):
    return {"id": version.skill_id, "name": version.name, "description": version.description, "version": version.version}


def agent_detail(agent):
    config = current_config(agent)
    skills = current_skills(config.skill_ids)
    return {
        **agent_summary(agent, config), "prompt": config.prompt,
        "skills": [skill_summary(skills[key]) for key in config.skill_ids],
    }


def skill_detail(skill):
    version = SkillVersion.objects.get(skill=skill, version=skill.version)
    configs = AgentConfig.objects.filter(
        agent__mounts__skill=skill, version=F("agent__config_version"),
    ).select_related("agent").order_by("agent_id")
    return {**skill_summary(version), "content": version.content,
            "agents": [agent_summary(config.agent, config) for config in configs]}


def agents(query):
    rows, cursor = paginate(Agent.objects.all(), CREATED_KEYS, context="agents", **query)
    versions = AgentConfig.objects.filter(agent__in=rows, version=F("agent__config_version"))
    by_id = {version.agent_id: version for version in versions}
    return {"items": [agent_summary(row, by_id[row.id]) for row in rows], "nextCursor": cursor}


def skills(query):
    rows, cursor = paginate(Skill.objects.all(), CREATED_KEYS, context="skills", **query)
    versions = current_skills([row.id for row in rows])
    return {"items": [skill_summary(versions[str(row.id)]) for row in rows], "nextCursor": cursor}


@transaction.atomic
def save_agent(agent_id, data):
    if agent_id is None:
        agent = Agent.objects.create()
        prior = None
    else:
        agent = get_object_or_404(Agent.objects.select_for_update(), pk=agent_id)
        if data["configVersion"] != agent.config_version:
            raise conflict("stale_version", "Agent configuration has changed. Reload it before saving.")
        prior = current_config(agent)

    old_ids = prior.skill_ids if prior else []
    ids = [str(key) for key in data["skillIds"]] if "skillIds" in data else old_ids
    if len(ids) != len(set(ids)):
        raise ValidationError({"skillIds": ["Each skill may be attached once."]})
    available = current_skills(set(ids) | set(old_ids), lock=True)
    if not set(ids).issubset(available):
        raise ValidationError({"skillIds": ["One or more skills do not exist."]})

    if "modelId" in data:
        model = registry.models().get(data["modelId"])
        if model is None:
            raise ValidationError({"modelId": ["Choose a configured model."]})
        model_key, model_name = model["id"], model["name"]
    else:
        model_key, model_name = prior.model_key, prior.model_name
    version = agent.config_version + int(prior is not None)
    AgentConfig.objects.create(
        agent=agent, version=version, name=data["name"] if "name" in data else prior.name,
        model_key=model_key, model_name=model_name, prompt=redact(data["prompt"]) if "prompt" in data else prior.prompt,
        skill_ids=ids,
    )
    if ids != old_ids:
        agent.mounts.exclude(skill_id__in=ids).delete()
        Mount.objects.bulk_create([Mount(agent=agent, skill_id=key) for key in ids if key not in old_ids])
    agent.config_version = version
    agent.save(update_fields=["config_version"])
    return agent_detail(agent)


@transaction.atomic
def set_started(agent_id, started):
    agent = get_object_or_404(Agent.objects.select_for_update(), pk=agent_id)
    if agent.started != started:
        agent.started = started
        agent.save(update_fields=["started"])
    current_skills(current_config(agent).skill_ids, lock=True)
    return agent_detail(agent)


@transaction.atomic
def delete_agent(agent_id):
    agent = get_object_or_404(Agent.objects.select_for_update(), pk=agent_id)
    if agent.started:
        raise conflict("agent_started", "Stop the Agent before deleting it.")
    runs = Run.objects.filter(session__agent=agent)
    outstanding = Attempt.objects.filter(run__session__agent=agent).filter(
        Q(state__in=UNSETTLED) | Q(registration_error__gt="") | (Q(job_id__gt="") & Q(registered=False))
    )
    if runs.filter(status__in=ACTIVE).exists() or outstanding.exists():
        raise conflict("agent_busy", "The Agent still has unfinished or unverified runs.")
    current_skills(current_config(agent).skill_ids, lock=True)
    receipt_ids = list(runs.values_list("receipt_id", flat=True))
    agent.delete()
    RequestReceipt.objects.filter(pk__in=receipt_ids).update(deleted_at=timezone.now(), digest="")


@transaction.atomic
def save_skill(skill_id, data):
    if skill_id is None:
        skill = Skill.objects.create()
        name, description, content = data["name"], data.get("description", ""), data["content"]
    else:
        skill = get_object_or_404(Skill.objects.select_for_update(), pk=skill_id)
        if skill.version != data["version"]:
            raise conflict("stale_version", "Skill has changed. Reload it before saving.")
        current = skill.versions.get(version=skill.version)
        skill.version += 1
        name = data.get("name", current.name)
        description = data.get("description", current.description)
        content = data.get("content", current.content)
    SkillVersion.objects.create(skill=skill, version=skill.version, name=name, description=redact(description), content=redact(content))
    skill.save(update_fields=["version"])
    return skill_detail(skill)


@transaction.atomic
def delete_skill(skill_id):
    skill = get_object_or_404(Skill.objects.select_for_update(), pk=skill_id)
    if skill.mounts.exists():
        raise conflict("skill_mounted", "Detach the skill from all Agents before deleting it.")
    skill.delete()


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
