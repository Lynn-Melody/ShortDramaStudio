"""Managed-workflow steps shared by the human review nodes."""

from scheduler.models import Execution
from scheduler.service import StateConflict
from scheduler.tasks import Failed
from scheduler.worker import DeliveryError, configured_scheduler

from . import human_review


HOLD = "humanReview"
DECISIONS = "humanDecisions"
BLOCKED = "blockedBy"


def hold(execution_id, checkpoint, kind, *, subject, context, round):
    """Settle this execution's finished provider requests, then suspend for a person's decision.

    Call only after every provider request this execution submitted has produced its result: settling
    declares them finished, and a held task is never checked against its provider again.
    """
    execution = Execution.objects.get(pk=execution_id)
    try:
        configured_scheduler().settle_provider_requests(
            execution.pk, jobs=execution.provider_jobs, reservations=execution.provider_reservations,
        )
    except StateConflict as exc:
        # Another request was reserved after this workflow's own requests finished. A retry would read the new
        # count and wrongly settle it, so fail instead: the reserved request sends the task to a provider check.
        raise DeliveryError("review_hold_unsettled", retryable=False) from exc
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


def keep_blocked(checkpoint):
    """Fail with the original error and drop the review hold, so a manual retry starts the workflow over."""
    failure = checkpoint[BLOCKED]
    return Failed(failure["code"], failure["message"], resume=False)
