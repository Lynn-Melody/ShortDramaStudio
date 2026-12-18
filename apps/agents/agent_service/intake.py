"""Idempotent admission, version and input snapshots, and session allocation."""

import hashlib
import json
from datetime import timedelta

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from contracts.agent_run_v1 import RUN_POSITIONS

from . import (
    art_director, director, image_producer, quality_reviewer, registry, screenwriter, script_reviewer,
    storyboard_director, video_producer,
)
from .errors import AgentError, conflict
from .configuration import current_config
from .output_schemas import ROLE_VERSIONS
from .models import Agent, ExecutionFence, Pool, RequestReceipt, Run, Session
from .platform import PlatformClient, PlatformUnavailable
from .redact import redact
from .recovery import reusable


REPLAY_RETENTION = timedelta(days=7)
PRODUCTION_PROMPTS = {
    "art_director": art_director, "director": director, "screenwriter": screenwriter, "script_reviewer": script_reviewer,
    "storyboard_director": storyboard_director, "image_producer": image_producer, "video_producer": video_producer,
    "image_reviewer": quality_reviewer, "image_prompt_reviewer": quality_reviewer,
}


def scope_for(data):
    return {name: data[name] for name in ("projectId", "taskId", "schemaVersion")}


def find_run(run_id, data, caller):
    return get_object_or_404(
        Run.objects.select_related("session"), pk=run_id, receipt__execution__project_id=data["projectId"],
        receipt__execution__task_id=data["taskId"], receipt__execution__caller=caller,
        snapshot__scope__schemaVersion=data["schemaVersion"],
    )


def verify_fence(fence, scope, caller):
    if str(fence.project_id) != scope["projectId"] or str(fence.task_id) != scope["taskId"] or fence.caller != caller:
        raise AgentError(404, "execution_not_found", "Execution is unavailable to this caller.")


def _replay(fence, step_key, digest):
    receipt = fence.receipts.select_related("run__session").filter(step_key=step_key).first()
    if receipt is None:
        return None
    if receipt.deleted_at is not None:
        raise AgentError(410, "agent_history_deleted", "The original Agent history has been deleted.")
    if receipt.digest != digest:
        raise conflict("step_conflict", "This execution step already has a different request.")
    return receipt.run


def _ref_key(ref):
    return ref["assetKey"], ref["kind"], ref["versionId"]


def accept(data, caller, platform=None):
    platform = platform or PlatformClient()
    scope = scope_for(data)
    execution_id, step_key = data["executionId"], data["stepKey"]
    normalized = {key: value for key, value in data.items() if key != "deadlineAt"}
    digest = hashlib.sha256(json.dumps(normalized, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    fence = ExecutionFence.objects.filter(pk=execution_id).first()
    if fence is not None:
        # Serialize against both concurrent admission and explicit execution freeze.
        with transaction.atomic():
            fence = ExecutionFence.objects.select_for_update().get(pk=execution_id)
            verify_fence(fence, scope, caller)
            if (run := _replay(fence, step_key, digest)) is not None:
                return run, False

    try:
        permitted = platform.context(execution_id, scope)
    except PlatformUnavailable as exc:
        raise AgentError(503, "platform_unavailable", "Execution authorization is temporarily unavailable.") from exc

    # Lock that survives a first-insertion race. The unique execution + step receipt
    # is committed together with its turn and snapshot.
    with transaction.atomic():
        fence, _ = ExecutionFence.objects.select_for_update().get_or_create(
            pk=execution_id, defaults={"project_id": scope["projectId"], "task_id": scope["taskId"], "caller": caller},
        )
        verify_fence(fence, scope, caller)
        if (run := _replay(fence, step_key, digest)) is not None:
            return run, False
        if fence.frozen or not permitted["active"] or permitted["deadlineAt"] <= timezone.now():
            raise conflict("execution_inactive", "Execution no longer accepts new runs.")
        if data["deadlineAt"] != permitted["deadlineAt"]:
            raise ValidationError({"deadlineAt": ["Must match the platform execution deadline."]})
        if not {_ref_key(ref) for ref in data["inputRefs"]} <= {_ref_key(ref) for ref in permitted["inputRefs"]}:
            raise ValidationError({"inputRefs": ["All references must be fixed inputs for this execution."]})

        agent = get_object_or_404(Agent.objects.select_for_update(), pk=data["agentId"])
        role, version = data["role"], data["stepVersion"]
        if RUN_POSITIONS.get(role) != agent.role:
            raise ValidationError({"agentId": ["This Agent is not assigned to the requested role."]})
        role_schema = ROLE_VERSIONS.get(role, {}).get(version)
        prompt_definition = PRODUCTION_PROMPTS[role]
        system_prompt = prompt_definition.system_prompt(version)
        if role_schema is None or not system_prompt:
            raise ValidationError({"role": ["Unsupported role and step version."]})
        if not agent.started:
            raise conflict("agent_stopped", "The Agent is stopped.")
        config = current_config(agent)
        model = registry.models().get(config.model_key)
        fixed_input = permitted["fixedInput"]
        # Only the platform can opt a project out. Historical executions require video.
        video_self_check = fixed_input.get("videoSelfCheck") is not False
        if not registry.supports(agent.role, model, video_self_check=video_self_check):
            raise conflict("agent_model_unavailable", "The Agent model is no longer configured.")
        if role == "video_producer":
            checking = version == video_producer.CHECK
            if not video_self_check and version != video_producer.PLAN:
                raise ValidationError({"role": ["Video self-check is disabled for this project."]})
            frames = [fixed_input[key] for key in ("firstFrame", "lastFrame") if fixed_input.get(key)]
            if (fixed_input.get("videoProducer") != str(agent.pk)
                    or data["inputRefs"] != frames or not (fixed_input.get("firstFrame") or fixed_input.get("handoffUploadId"))
                    or checking != bool(fixed_input.get("videoReviewUploadId"))):
                raise ValidationError({"role": ["Video production requires the bound Agent and fixed media."]})
        production_check = data["role"] == "image_producer" and data["stepVersion"] == image_producer.CHECK_VERSION
        if production_check and fixed_input.get("imageProductionAgentId") != str(agent.pk):
            raise ValidationError({"agentId": ["This Agent is not bound to the current image production task."]})
        if data["role"] == "image_reviewer" or production_check:
            if "image" not in model["capabilities"] or not fixed_input.get("candidateUploadId"):
                raise ValidationError({"role": ["Image review requires a visual model and an authorized candidate upload."]})
            if data["role"] == "image_reviewer" and (views := fixed_input.get("imageReviewViews")):
                role_schema = registry.restrict_image_review_views(role_schema, views)
        prompt = redact(data["prompt"])
        if redact(data["sessionName"]) != data["sessionName"]:
            raise ValidationError({"sessionName": ["Session names cannot contain signed grants or credentials."]})
        session, created = Session.objects.select_for_update().get_or_create(agent=agent, name=data["sessionName"])
        if not created and session.runs.exclude(
            receipt__execution__project_id=scope["projectId"],
            receipt__execution__task_id=scope["taskId"], snapshot__role=role,
        ).exists():
            raise conflict("session_mismatch", "A session belongs to one task and role.")
        if data["preserveTurns"] and max(data["preserveTurns"]) >= session.next_turn:
            raise ValidationError({"preserveTurns": ["Preserved turns must already exist in this session."]})
        pool, _ = Pool.objects.get_or_create(key=model["pool"])
        receipt = RequestReceipt.objects.create(
            execution=fence, step_key=step_key, digest=digest, expires_at=permitted["deadlineAt"] + REPLAY_RETENTION,
        )
        now = timezone.now()
        snapshot = {
            "scope": scope, "prompt": prompt, "inputRefs": data["inputRefs"],
            "fixedInput": redact(fixed_input), "preserveTurns": data["preserveTurns"],
            "role": data["role"], "stepVersion": data["stepVersion"], "schema": role_schema,
            "configVersion": config.version, "systemPrompt": redact(system_prompt),
            "productionPromptVersion": prompt_definition.PROMPT_VERSION, "model": model, "tools": [],
        }
        recovered = reusable(session, fence, step_key, snapshot)
        completed = {}
        if recovered is not None:
            source, value = recovered
            snapshot["recoveredFrom"] = source
            completed = {
                "status": "succeeded", "finished_at": now,
                "result": {"schemaVersion": version, "data": value},
                "reply": json.dumps(value, ensure_ascii=False, indent=2),
            }
        run = Run.objects.create(
            receipt=receipt, session=session, pool=pool, turn_no=session.next_turn, deadline=permitted["deadlineAt"],
            snapshot=snapshot, **completed,
        )
        session.next_turn += 1
        session.last_activity = now
        session.save(update_fields=["next_turn", "last_activity"])
        return run, True


def present(run):
    return {
        "id": run.id, "agentId": run.session.agent_id, "sessionId": run.session_id, "turnId": run.turn_id,
        "turnNo": run.turn_no, "status": run.status, "deadlineAt": run.deadline, "result": run.result, "error": run.error,
    }
