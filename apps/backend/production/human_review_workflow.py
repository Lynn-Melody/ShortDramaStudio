"""Managed-workflow steps shared by the human review nodes."""

from scheduler.models import Execution, ExecutionState
from scheduler.service import StateConflict
from scheduler.tasks import Failed
from scheduler.worker import DeliveryError, configured_scheduler

from . import human_review


HOLD = "humanReview"
DECISIONS = "humanDecisions"
BLOCKED = "blockedBy"


def hold(execution_id, checkpoint, kind, *, subject, context, round):
    """Settle this execution's finished provider requests, then suspend for a person's decision."""
    execution = Execution.objects.get(pk=execution_id)
    try:
        configured_scheduler().settle_provider_requests(execution.pk, jobs=execution.provider_jobs)
    except StateConflict as exc:
        raise DeliveryError("review_hold_unsettled") from exc
    return human_review.await_review(checkpoint, kind, subject=subject, context=context, round=round)


def consume(checkpoint):
    """Return the decided review and the checkpoint without its hold, with the decision recorded."""
    review = human_review.decided_review(checkpoint)
    entry = {"kind": review.kind, "round": review.round, "decision": review.decision, "comment": review.comment}
    rest = {key: value for key, value in checkpoint.items() if key != HOLD}
    rest[DECISIONS] = [*checkpoint.get(DECISIONS, ()), entry]
    return review, rest


def decisions(checkpoint, kind):
    return [entry for entry in checkpoint.get(DECISIONS, ()) if entry["kind"] == kind]


def next_round(checkpoint, kind):
    return len(decisions(checkpoint, kind)) + 1


def previous_comment(checkpoint, kind):
    earlier = decisions(checkpoint, kind)
    return (earlier[-1]["comment"] or None) if earlier else None


def blocked(checkpoint, failure):
    """Keep the original failure so 「保持阻塞」 can return it unchanged."""
    return {**checkpoint, BLOCKED: {"code": failure.error_code, "message": failure.message}}


def keep_blocked(execution_id, review, checkpoint):
    """Fail with the original error. A manual retry after that starts the workflow over."""
    failure = checkpoint[BLOCKED]
    retried = Execution.objects.filter(
        task_id=review.task_id, started_at__gt=review.execution.started_at, state=ExecutionState.FAILED,
        result__error_code=failure["code"],
    ).exclude(pk=execution_id).exists()
    return {} if retried else Failed(failure["code"], failure["message"])
