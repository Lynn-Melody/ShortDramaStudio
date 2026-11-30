"""Freeze an execution and expose correlated evidence to the independent verifier."""

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone

from .errors import AgentError, conflict
from .intake import present, verify_fence
from .models import Attempt, ExecutionFence, Run, unresolved_attempts
from .platform import PlatformClient, PlatformUnavailable, job_step
from .queue import finish, locked_run, problem


def by_scope(execution_id, scope):
    return get_object_or_404(ExecutionFence, pk=execution_id, project_id=scope["projectId"], task_id=scope["taskId"])


def freeze(execution_id, scope, platform=None):
    if not ExecutionFence.objects.filter(pk=execution_id).exists():
        try:
            (platform or PlatformClient()).context(execution_id, scope)
        except PlatformUnavailable as exc:
            raise AgentError(503, "platform_unavailable", "Execution authorization is temporarily unavailable.") from exc
    with transaction.atomic():
        fence, _ = ExecutionFence.objects.select_for_update().get_or_create(
            pk=execution_id, defaults={"project_id": scope["projectId"], "task_id": scope["taskId"], "caller": "workflow"},
        )
        verify_fence(fence, scope, "workflow")
        if not fence.frozen:
            fence.frozen = True
            fence.save(update_fields=["frozen"])


def evidence(fence):
    now = timezone.now()
    runs = list(Run.objects.filter(receipt__execution=fence).select_related("session").order_by("created_at", "id"))
    by_run = {run.id: run for run in runs}
    attempts = Attempt.objects.filter(run_id__in=by_run).order_by("created_at", "id")
    live = {run.id for run in runs if run.lease_until is not None and run.lease_until > now}
    unsettled = attempts.filter(unresolved_attempts()).exists()
    return {
        "frozen": fence.frozen, "requestsSettled": fence.frozen and not live and not unsettled,
        "runs": [present(run) for run in runs],
        "attempts": [
            {"attemptId": attempt.key, "runId": attempt.run_id, "phase": attempt.phase,
             "provider": by_run[attempt.run_id].snapshot["model"]["provider"], "stepKey": job_step(attempt),
             "state": attempt.state, "jobId": attempt.job_id, "registered": attempt.registered,
             "registrationError": attempt.registration_error, "conflictingJobIds": attempt.conflicting_job_ids,
             "liveLease": attempt.run_id in live}
            for attempt in attempts
        ],
    }


@transaction.atomic
def resolve(execution_id, scope, attempt_key, data):
    fence = by_scope(execution_id, scope)
    fence = ExecutionFence.objects.select_for_update().get(pk=fence.pk)
    if not fence.frozen:
        raise conflict("execution_not_frozen", "Freeze Agent execution before confirming external evidence.")
    attempt = get_object_or_404(Attempt, key=attempt_key, run__receipt__execution=fence)
    run = locked_run(attempt.run_id)
    attempt = Attempt.objects.select_for_update().get(pk=attempt.pk)
    if run.lease_until is not None and run.lease_until > timezone.now():
        raise conflict("live_lease", "A Worker still holds this run.")
    evidence_kind, job_id = data["evidence"], data.get("jobId")
    if evidence_kind == "no_job":
        matches = not attempt.job_id and not attempt.registration_error
    elif evidence_kind == "job_inactive":
        matches = bool(job_id and job_id == attempt.job_id and attempt.registered and not attempt.registration_error)
    else:
        recorded = {attempt.job_id, *attempt.conflicting_job_ids} - {""}
        matches = bool(attempt.registration_error and recorded and set(data["jobIds"]) == recorded)
    if not matches:
        raise conflict("evidence_changed", "Provider evidence has changed or its job registration is unresolved.")
    if attempt.state != "resolved":
        attempt.state = "resolved"
        attempt.save(update_fields=["state"])
        if run.finished_at is None and not run.attempts.filter(unresolved_attempts()).exists():
            finish(run, "failed", error=problem("provider_reconciled", "Provider reconciliation ended this run."))
