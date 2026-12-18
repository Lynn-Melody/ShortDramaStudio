"""Verify finished Agent work without submitting provider requests or scheduling retries."""

from dataclasses import dataclass

import httpx
from django.conf import settings
from django.db import transaction
from django.db.models import F
from rest_framework.exceptions import ValidationError

from contracts.agent_run_v1 import AgentExecutionEvidence
from contracts.production_v1 import VERSION, validated
from scheduler.models import DispatchKind, Execution, ExecutionState, Schedule, TaskState
from scheduler.service import PROVIDER_CHECK, StateConflict
from scheduler.worker import configured_scheduler


PURE_TASKS = {"series_story", "series_visual_plan", "episode_script", "episode_breakdown"}
REPAIR_PHASES = ("format_repair", "format_repair_2", "format_repair_3")
PURE_FAILURES = {
    "agent_step_failed", "script_review_rejected", "script_review_limit",
    "invalid_series_art", "series_art_revision_inventory_changed", "invalid_workflow_result",
}


def candidates(project=None, execution=None):
    rows = Execution.objects.filter(
        state=ExecutionState.FAILED, task__current_execution_id=F("pk"), task__state=TaskState.WAITING,
        task__blocked_reason=PROVIDER_CHECK, task__retry_at__isnull=True, provider_jobs_checked_at__isnull=True,
        provider_requests_reserved=True, workflow_accepted_at__isnull=False, ended_at__isnull=False,
        task__definition_version=VERSION, result__outcome="failed", result__retryable=False,
    ).select_related("task")
    if project:
        rows = rows.filter(task__schedule_id=project)
    if execution:
        rows = rows.filter(pk=execution)
    return rows.order_by("pk")


@dataclass(frozen=True)
class Candidate:
    scope: dict
    jobs: dict
    error_code: str
    checkpoint_run: str | None
    completed_steps: dict
    first_asset_draft: bool


def candidate(execution):
    jobs = execution.provider_jobs
    if not isinstance(jobs, dict) or not jobs or not all(key.startswith("agent:") for key in jobs):
        return None
    dispatches = {d.kind: d for d in execution.dispatches.all()}
    if (set(dispatches) != {DispatchKind.LOCAL, DispatchKind.MANAGED}
            or any(d.delivered_at is None or d.lease_id or d.lease_until for d in dispatches.values())):
        return None
    payload = dispatches[DispatchKind.MANAGED].payload
    if not isinstance(payload, dict) or not isinstance(payload.get("checkpoint"), dict):
        return None
    task = execution.task
    code = execution.result.get("error_code")
    if not isinstance(code, str):
        return None
    checkpoint = payload["checkpoint"]
    first_asset_draft = payload.get("name") == "global_visual_asset"
    completed_steps = {}
    if first_asset_draft:
        # This exact checkpoint precedes the writer's first response. In particular
        # image approval, generation and repair all persist additional checkpoint keys.
        work = checkpoint.get("promptWork")
        if (task.task_type not in {"character_asset", "scene_asset", "prop_asset"}
                or code != "asset_prompt_writer_failed"
                or set(checkpoint) - {"round", "promptWork", "imageProvider"}
                or type(checkpoint.get("round", 0)) is not int or checkpoint.get("round", 0) != 0
                or not isinstance(work, dict) or set(work) != {"draftRunId"}
                or not isinstance(work["draftRunId"], str) or not work["draftRunId"]
                or execution.uploads.exists()):
            return None
        run = work["draftRunId"]
    elif task.task_type in PURE_TASKS and payload.get("name") == task.task_type and code in PURE_FAILURES:
        if set(checkpoint) - {"results", "runId"} or not isinstance(checkpoint.get("results"), dict):
            return None
        completed_steps = checkpoint["results"]
        if any(not isinstance(step, dict) or set(step) != {"turnNo", "data"} for step in completed_steps.values()):
            return None
        run = checkpoint.get("runId")
        if "runId" in checkpoint and not isinstance(run, str):
            return None
    else:
        return None
    scope = {"projectId": str(task.schedule_id), "taskId": str(task.pk), "schemaVersion": task.definition_version}
    return Candidate(scope, jobs, code, run, completed_steps, first_asset_draft)


class EvidenceUnavailable(Exception):
    pass


def read_evidence(method, execution_id, scope, token):
    url = f"{settings.AGENT_SERVICE_URL.rstrip('/')}/internal/v1/agent-executions/{execution_id}"
    args = {"params": scope} if method == "GET" else {"json": {**scope, "executionId": str(execution_id)}}
    try:
        response = httpx.request(method, url, **args, headers={"Authorization": f"Bearer {token}"},
                                 timeout=5, trust_env=False, follow_redirects=False)
        if response.status_code != 200:
            raise EvidenceUnavailable
        body = response.json()
        # A malformed affirmative value must never be coerced to True by the wire serializer.
        if (type(body["frozen"]) is not bool or type(body["requestsSettled"]) is not bool
                or any(type(a["liveLease"]) is not bool or type(a["registered"]) is not bool for a in body["attempts"])):
            raise EvidenceUnavailable
        validated(AgentExecutionEvidence, body)
        return body
    except (httpx.HTTPError, ValueError, ValidationError, KeyError, TypeError) as exc:
        raise EvidenceUnavailable from exc


def matches(current, evidence):
    runs = evidence["runs"]
    run_ids = {r["id"] for r in runs}
    if (not runs or len(run_ids) != len(runs) or current.first_asset_draft and len(runs) != 1
            or current.checkpoint_run is not None and current.checkpoint_run not in run_ids):
        return False
    # Every previously adopted checkpoint result must still have a terminal run
    # with the same turn and data; the pending run is correlated by its UUID.
    adopted = list(current.completed_steps.values())
    for run in runs:
        if run["id"] != current.checkpoint_run:
            result = {"turnNo": run["turnNo"], "data": (run["result"] or {}).get("data")}
            if run["status"] != "succeeded" or result not in adopted:
                return False
            adopted.remove(result)
        if run["status"] == "succeeded" and run["result"] is not None and run["error"] is None:
            continue
        if (run["status"] != "failed" or run["result"] is not None
                or (run["error"] or {}).get("code") != "invalid_model_output"):
            return False
    if adopted:
        return False
    observed = {}
    provider_ids = set()
    phases = {run_id: set() for run_id in run_ids}
    for attempt in evidence["attempts"]:
        step, run, phase = attempt["stepKey"], attempt["runId"], attempt["phase"]
        if (step != f"agent:{attempt['attemptId']}" or step in observed
                or run not in phases or phase in phases[run] or phase not in ("answer", "summary", *REPAIR_PHASES)
                or attempt["state"] != "completed" or not attempt["jobId"]
                or attempt["registered"] is not True or attempt["liveLease"] is not False
                or attempt["registrationError"] != "" or attempt["conflictingJobIds"] != []):
            return False
        provider_id = (attempt["provider"], attempt["jobId"])
        if provider_id in provider_ids:
            return False
        provider_ids.add(provider_id)
        phases[run].add(phase)
        observed[step] = {"provider": attempt["provider"], "job_id": attempt["jobId"]}
    for completed in phases.values():
        repairs = completed.intersection(REPAIR_PHASES)
        if "answer" not in completed or repairs != set(REPAIR_PHASES[:len(repairs)]):
            return False
    return observed == current.jobs


def verify(execution, *, apply, token):
    current = candidate(execution)
    if current is None:
        return "ineligible"
    try:
        first = read_evidence("GET", execution.pk, current.scope, token)
        if not matches(current, first) or first["frozen"] and not first["requestsSettled"]:
            return "unsettled"
        if not apply:
            return "eligible"
        frozen = read_evidence("POST", execution.pk, current.scope, token)
        if (not frozen["frozen"] or not frozen["requestsSettled"] or not matches(current, frozen)
                or first["runs"] != frozen["runs"] or first["attempts"] != frozen["attempts"]):
            return "changed"
        if read_evidence("GET", execution.pk, current.scope, token) != frozen:
            return "changed"
    except EvidenceUnavailable:
        return "unavailable"

    with transaction.atomic():
        # Match the schedule lock used by late job registration and manual recovery.
        if not Schedule.objects.select_for_update().filter(pk=execution.task.schedule_id).first():
            return "changed"
        latest = candidates(project=execution.task.schedule_id, execution=execution.pk).first()
        if latest is None or candidate(latest) != current:
            return "changed"
        try:
            configured_scheduler().confirm_provider_jobs_inactive(execution.pk, jobs=current.jobs)
        except StateConflict:
            return "changed"
    return "confirmed"
