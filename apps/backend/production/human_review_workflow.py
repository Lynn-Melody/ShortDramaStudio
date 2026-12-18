"""Managed-workflow steps shared by the human review nodes."""

from scheduler.tasks import Failed

from . import human_review


HOLD = "humanReview"
DECISIONS = "humanDecisions"
BLOCKED = "blockedBy"


def hold(execution_id, checkpoint, kind, *, subject, context, round):
    """Suspend for a person's decision.

    Return this only from a step after the ones that made this execution's provider requests, once their results
    are in the persisted checkpoint. The scheduler then settles exactly the requests known at that checkpoint as it
    holds, and fails the execution for a provider check if any were reserved or registered since.
    """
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
