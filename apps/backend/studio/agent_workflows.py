"""Advance one durable step per scheduler tick using the Agent runtime API."""

import json

import httpx
from django.conf import settings
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from contracts.agent_run_v1 import AgentRun
from contracts.production_v1 import validated
from production.character_voice import advance_character_voice
from production.episode_breakdown_workflow import episode_breakdown_step
from production.episode_script_workflow import episode_script_step
from production.global_visual_workflow import advance_global_visual_asset
from production.series_plan_workflow import ART_REVIEW_POLICY, AgentStep, story_step, visual_step
from production.shot_image_workflow import advance_shot_image
from production.rough_cut import advance_rough_cut
from production.shot_video_workflow import advance_native_shot_video
from scheduler.tasks import Failed
from scheduler.worker import DeliveryError


WORKFLOWS = {
    "series_story": ("series-plan", "agentBindings", story_step),
    "series_visual_plan": ("series-plan", "agentBindings", visual_step),
    "episode_script": ("episode-script", "episodeScriptAgents", episode_script_step),
    "episode_breakdown": ("episode-breakdown", "episodeBreakdownAgents", episode_breakdown_step),
}
AGENT_RUNS_PATH = "/internal/v1/agent-runs"


def _request(method, path, request, *, params=None, data=None):
    if not settings.AGENT_SERVICE_URL or not settings.AGENT_RUN_TOKEN:
        raise DeliveryError("agent_workflow_not_configured", retryable=False)
    remaining = (request.deadline_at - timezone.now()).total_seconds()
    if remaining <= 0:
        raise DeliveryError("agent_workflow_deadline_elapsed")
    try:
        response = httpx.request(
            method, f"{settings.AGENT_SERVICE_URL.rstrip('/')}{path}",
            params=params, json=data, headers={"Authorization": f"Bearer {settings.AGENT_RUN_TOKEN}"},
            timeout=min(5, remaining), trust_env=False,
        )
    except (httpx.HTTPError, ValueError) as exc:
        raise DeliveryError("agent_workflow_transport_failed") from exc
    if response.status_code not in (200, 202):
        retry = response.status_code in (408, 425, 429) or response.status_code >= 500
        raise DeliveryError(f"agent_workflow_http_{response.status_code}", retryable=retry)
    try:
        return validated(AgentRun, response.json())
    except (ValueError, ValidationError) as exc:
        raise DeliveryError("agent_workflow_invalid_response") from exc


def advance_workflow(request, inputs, checkpoint):
    if request.name == "character_voice":
        return advance_character_voice(request, inputs, checkpoint)
    if request.name == "global_visual_asset":
        return advance_global_visual_asset(request, inputs, checkpoint, _request)
    if request.name == "shot_image":
        return advance_shot_image(request, inputs, checkpoint, _request)
    if request.name == "native_rough_cut":
        return advance_rough_cut(request, inputs)
    if request.name == "native_shot_video":
        return advance_native_shot_video(request, inputs, checkpoint, _request)
    workflow = WORKFLOWS.get(request.name)
    if workflow is None:
        return Failed("agent_workflow_unknown")
    prefix, bindings, decide = workflow
    results = checkpoint.get("results", {})
    # Review policies travel with the checkpoint so retries keep the same contract.
    fixed = {key: checkpoint[key] for key in ("artReview", "artPlanVersion") if key in checkpoint}
    if request.name in ("series_story", "episode_script"):
        # Keep the contract of an execution that still has receipts from before the upgrade.
        if not checkpoint or checkpoint.get("publishedScriptReview"):
            fixed["publishedScriptReview"] = True
        step = decide(results, published_review=fixed.get("publishedScriptReview", False))
    elif request.name == "series_visual_plan":
        if not checkpoint:
            fixed["artReview"] = ART_REVIEW_POLICY
            if version := inputs.get("artPlanVersion"):
                fixed["artPlanVersion"] = version
        step = visual_step(results, inputs, fixed.get("artReview"), version=fixed.get("artPlanVersion"))
    else:
        step = decide(results, visual_designs="characterDesigns" in inputs, version=inputs.get("breakdownVersion"))
    if not isinstance(step, AgentStep):
        return step

    scope = {"projectId": str(request.schedule_id), "taskId": str(request.task_id),
             "schemaVersion": request.definition_version}
    if "runId" not in checkpoint:
        session_name = f"{request.execution_id}/{step.binding}"
        if fixed.get("artPlanVersion"):
            session_name = f"{request.schedule_id}/art-director/series-visual"
        if request.name == "episode_breakdown" and inputs.get("directorSessionByEpisode"):
            session_name = f"{request.schedule_id}/director/{request.task_id}"
        prompt = step.prompt
        if request.name == "series_story" and inputs.get("characterVoices") and step.key in ("draft", "revise"):
            prompt += (" 给有台词的角色填写 voiceDescription，用至少二十个字符描述常态声线、口音、音高和说话节奏。"
                       "无台词人物省略 voiceDescription，各人物 name 保持唯一。")
        if request.name == "series_visual_plan" and inputs.get("imageReviewer"):
            prompt += (" 为场景描述入口、通道、关键陈设的相对位置及必须可见的剧情区域。"
                       "若关键区域确实需要补拍反向视角，在场景中额外填写 reverseViewPrompt，描述必须看见的区域。")
        if request.name == "episode_breakdown" and "nativeSpeakers" in inputs:
            prompt += (" 每句 dialogue.speaker 必须逐字使用下列固定人物名字。"
                       "旁白或画外音也要按实际说话人物标注。上一镜有对白时续拍应省略 sourceOutMs。"
                       "固定人物名单：" + json.dumps(inputs["nativeSpeakers"], ensure_ascii=False))
        data = {
            **scope, "executionId": str(request.execution_id), "deadlineAt": request.deadline_at.isoformat(),
            "stepKey": f"{prefix}.{step.key}", "stepVersion": step.version, "role": step.role,
            "agentId": inputs[bindings][step.binding], "sessionName": session_name,
            "prompt": prompt, "preserveTurns": list(step.preserve),
        }
        run = _request("POST", AGENT_RUNS_PATH, request, data=data)
        return {**fixed, "results": results, "runId": str(run["id"])}

    run = _request("GET", f"{AGENT_RUNS_PATH}/{checkpoint['runId']}", request, params=scope)
    if run["status"] in ("failed", "expired"):
        return Failed("agent_step_failed", f"Agent step {step.key} did not succeed.")
    if run["status"] != "succeeded":
        return checkpoint
    if run["result"] is None or run["result"]["schemaVersion"] != step.version:
        return Failed("agent_step_failed", f"Agent step {step.key} returned an unexpected result contract.")
    result = {"turnNo": run["turnNo"], "data": run["result"]["data"]}
    return {**fixed, "results": {**results, step.key: result}}
