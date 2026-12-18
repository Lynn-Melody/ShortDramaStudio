"""PostgreSQL polling, pool capacity, and renewable lease ownership."""

from datetime import timedelta

from django.db import transaction
from django.db.models import Exists, F, Min, OuterRef, Q, Subquery
from django.db.models.fields import IntegerField
from django.db.models.functions import Cast, Greatest, Least, Now
from django.utils import timezone

from .models import ACTIVE, UNSETTLED, Attempt, ExecutionFence, Pool, PoolProject, Run, Session
from .output_validation import safe_evidence


RETRY_DELAY = timedelta(seconds=3)
LEASE_PADDING = timedelta(seconds=15)


def finish(run, status, *, error=None, result=None, reply=None):
    run.status = status
    run.error = error
    run.result = result
    run.reply = reply
    run.finished_at = timezone.now()
    run.lease_until = None
    run.save(update_fields=["status", "error", "result", "reply", "finished_at", "lease_until"])
    Session.objects.filter(pk=run.session_id).update(last_activity=Greatest("last_activity", run.finished_at))


def problem(code, detail):
    return {"code": code, "detail": detail}


def expired(run):
    finish(run, "expired", error=problem("execution_expired", "Execution authorization ended before this call."))


@transaction.atomic
def expire_queue():
    run = Run.objects.select_for_update(skip_locked=True).filter(
        status="queued", deadline__lte=timezone.now(),
    ).order_by("deadline").first()
    if run is not None:
        expired(run)


def claim():
    active_runs = Run.objects.filter(pool_id=OuterRef("pk"), status__in=ACTIVE)
    candidates = Pool.objects.filter(Exists(active_runs)).order_by(F("last_claimed").asc(nulls_first=True), "pk")
    for key in candidates.values_list("pk", flat=True):
        if item := _claim_pool(key):
            return item
    return None


@transaction.atomic
def _claim_pool(key):
    now = timezone.now()
    pool = Pool.objects.select_for_update(skip_locked=True).filter(pk=key).first()
    if pool is None:
        return None
    runs = pool.runs.filter(status__in=ACTIVE)
    unsettled_attempts = Attempt.objects.filter(run_id=OuterRef("pk"), state__in=UNSETTLED)
    held = runs.filter(Q(lease_until__gt=now) | Q(Exists(unsettled_attempts)))
    occupied = held.count()
    # Use the tightest active snapshot when a deployment changes a shared pool limit.
    capacity = runs.aggregate(value=Min(Cast("snapshot__model__parallelism", IntegerField())))["value"]
    if capacity is None:
        return None
    predecessor = Run.objects.filter(session_id=OuterRef("session_id"), turn_no__lt=OuterRef("turn_no"),
                                     status__in=ACTIVE)
    project_turn = PoolProject.objects.filter(pool=pool, project_id=OuterRef("receipt__execution__project_id"))
    eligible = runs.filter(
        Q(lease_until__isnull=True) | Q(lease_until__lte=now), next_action_at__lte=now,
    ).filter(~Exists(predecessor), ~Exists(unsettled_attempts.filter(state="disputed"))).exclude(
        Q(status="reconciling") & (Q(deadline__lte=now) | Q(receipt__execution__frozen=True))
        & Q(Exists(unsettled_attempts)),
    )
    if occupied >= capacity:
        eligible = eligible.filter(Exists(held.filter(pk=OuterRef("pk"))))
    run = eligible.annotate(last_served=Subquery(project_turn.values("last_claimed")[:1])).select_related(
        "receipt__execution",
    ).select_for_update(skip_locked=True, of=("self",)).order_by(
        F("last_served").asc(nulls_first=True), "created_at", "pk",
    ).first()
    if run is None:
        return None
    run.status = "running"
    run.generation += 1
    run.lease_until = now + timedelta(seconds=run.snapshot["model"]["timeoutSeconds"]) + LEASE_PADDING
    run.save(update_fields=["status", "generation", "lease_until"])
    pool.last_claimed = now
    pool.save(update_fields=["last_claimed"])
    PoolProject.objects.update_or_create(
        pool=pool, project_id=run.receipt.execution.project_id, defaults={"last_claimed": now},
    )
    return run.pk, run.generation


def owned(run, generation):
    return run.generation == generation and run.lease_until is not None and run.lease_until > timezone.now()


def locked_run(run_id):
    return Run.objects.select_related("receipt", "session").select_for_update(of=("self",)).get(pk=run_id)


@transaction.atomic
def defer(run_id, generation, status="running"):
    run = locked_run(run_id)
    if not owned(run, generation):
        return
    run.status = status
    run.lease_until = None
    run.next_action_at = timezone.now() + RETRY_DELAY
    run.save(update_fields=["status", "lease_until", "next_action_at"])


@transaction.atomic
def prepare_call(run_id, generation, execution_id, phase, manifest, *, existing=None):
    """Associate an external call with a live lease before leaving the transaction."""
    fence = ExecutionFence.objects.select_for_update().get(pk=execution_id)
    run = locked_run(run_id)
    now = timezone.now()
    if not owned(run, generation) or fence.frozen or run.deadline <= now:
        return None
    run.lease_until = now + timedelta(seconds=run.snapshot["model"]["timeoutSeconds"]) + LEASE_PADDING
    run.save(update_fields=["lease_until"])
    if existing is not None:
        return run.attempts.get(pk=existing)
    return run.attempts.create(phase=phase, generation=generation, manifest=manifest)


def call_authorization(run_id, generation):
    earlier = Run.objects.filter(session_id=OuterRef("session_id"), turn_no__lt=OuterRef("turn_no"), status__in=ACTIVE)
    disputed = Attempt.objects.filter(run_id=OuterRef("pk"), state="disputed")
    return Run.objects.filter(
        pk=run_id, generation=generation, status="running", lease_until__gt=Now(),
        deadline__gt=Now(), receipt__execution__frozen=False,
    ).filter(~Exists(disputed)).annotate(
        deadline_at=Least("deadline", "lease_until"), predecessor_reopened=Exists(earlier),
    ).values_list("deadline_at", "predecessor_reopened").first()


def cancel_unsent(attempt_id, generation, *, retry=False):
    attempt = Attempt.objects.filter(pk=attempt_id, generation=generation, state="intent", job_id="")
    if retry:
        attempt.delete()
    else:
        attempt.update(state="rejected")


def reopen_for_evidence(run):
    if run.finished_at is None:
        return
    run.status = "reconciling"
    run.finished_at = None
    run.result = run.reply = run.error = None
    run.save(update_fields=["status", "finished_at", "result", "reply", "error"])


@transaction.atomic
def store_evidence(attempt_id, evidence, value):
    """Late responses may add evidence. Only the current lease owner completes the run."""
    run_id = Attempt.objects.values_list("run_id", flat=True).get(pk=attempt_id)
    run = locked_run(run_id)
    attempt = Attempt.objects.select_for_update().get(pk=attempt_id)
    job = evidence.job_id
    if job and attempt.job_id and job != attempt.job_id:
        if job not in attempt.conflicting_job_ids:
            attempt.conflicting_job_ids.append(job)
        elif attempt.state == "resolved" and evidence.state != "submitted":
            return attempt
        attempt.registration_error = "provider_job_conflict"
        attempt.state = "disputed"
        attempt.save(update_fields=["registration_error", "state", "conflicting_job_ids"])
        reopen_for_evidence(run)
        return attempt

    new_job = bool(job and not attempt.job_id)
    if new_job:
        attempt.job_id = job
        attempt.registered = False
    if attempt.state == "resolved" and (new_job or (job and evidence.state == "submitted")):
        attempt.state = "disputed"
        reopen_for_evidence(run)
    elif attempt.state in UNSETTLED and attempt.state != "disputed":
        # A transport error on a later poll does not erase a confirmed job ID or receipt.
        attempt.state = "submitted" if evidence.state == "unknown" and attempt.job_id else evidence.state
        if evidence.state == "completed" and attempt.phase != "summary":
            attempt.raw_response = safe_evidence(evidence.result)
        attempt.response = value
        if evidence.usage:
            attempt.usage = evidence.usage
    attempt.save(update_fields=["state", "job_id", "registered", "response", "raw_response", "usage"])
    return attempt
