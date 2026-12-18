"""Human review holds: record a suspended review, accept a decision, and release the task."""

from datetime import timedelta
from uuid import UUID, uuid4

from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from contracts import production_v1 as v1
from scheduler.models import Schedule
from scheduler.tasks import AwaitReview, PlanError
from scheduler.worker import configured_scheduler

from .models import HumanReview, Project


NODES = ("seriesStory", "characterFront", "aiReviewOverride")
DECISIONS = {
    HumanReview.Kind.SERIES_STORY: ("approve", "revise"),
    HumanReview.Kind.CHARACTER_FRONT: ("approve", "revise"),
    HumanReview.Kind.IMAGE_REVIEW_OVERRIDE: ("force_adopt", "redo", "keep_blocked"),
}
NEEDS_COMMENT = frozenset({"revise", "redo"})
MAX_COMMENT = 2000
# Paid image rounds a person may request for one task; production records are bounded by the same number.
MAX_IMAGE_ROUNDS = v1.MAX_HUMAN_ROUNDS


class ReviewConflict(Exception):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def frozen_settings():
    """The review nodes a new project fixes at creation."""
    return {node: node in settings.HUMAN_REVIEW for node in NODES}


def enabled(inputs, node):
    """Older projects without a frozen setting keep every node off."""
    return bool((inputs.get("humanReview") or {}).get(node))


def await_review(checkpoint, kind, *, subject, context=None, round=1):
    """Build the hold a managed workflow returns. The review ID is kept in the resume checkpoint."""
    if kind not in DECISIONS:
        raise PlanError(f"Unknown review kind {kind!r}")
    review_id = str(uuid4())
    review = {"id": review_id, "kind": kind, "round": round, "subject": subject, "context": context or {}}
    return AwaitReview({**checkpoint, "humanReview": {"id": review_id, "kind": kind, "round": round}}, review)


def record_hold(execution, review):
    """Task-class hold handler, called by the scheduler inside the suspending transaction."""
    try:
        review_id = UUID(str(review["id"]))
        kind, round_no = review["kind"], review["round"]
    except (KeyError, ValueError) as exc:
        raise PlanError("A review hold needs an id, kind and round") from exc
    if kind not in DECISIONS or type(round_no) is not int or round_no < 1:
        raise PlanError("Invalid review kind or round")
    if not isinstance(review.get("subject"), dict) or not isinstance(review.get("context", {}), dict):
        raise PlanError("Review subject and context must be objects")
    task = execution.task
    project = Project.objects.filter(schedule_id=task.schedule_id).first()
    if project is None:
        raise PlanError("A review hold needs a production project")
    HumanReview.objects.filter(task=task, state=HumanReview.State.PENDING).update(state=HumanReview.State.SUPERSEDED)
    HumanReview.objects.create(
        id=review_id, project=project, task=task, execution=execution, kind=kind, round=round_no,
        subject=review["subject"], context=review.get("context", {}),
    )


def decided_review(checkpoint):
    """Return the decided review a resumed workflow continues from, or None before any hold."""
    hold = checkpoint.get("humanReview")
    if not hold:
        return None
    review = HumanReview.objects.filter(pk=hold["id"]).first()
    if review is None or review.state != HumanReview.State.DECIDED:
        raise PlanError("The resumed workflow has no decided review")
    return review


def allowed_decisions(review):
    """Image reviews stop offering paid rework once a task has used its rounds."""
    allowed = DECISIONS[review.kind]
    if review.kind != HumanReview.Kind.SERIES_STORY and review.round >= MAX_IMAGE_ROUNDS:
        allowed = tuple(decision for decision in allowed if decision not in NEEDS_COMMENT)
    return allowed


def _validated(review, decision, comment):
    if decision not in allowed_decisions(review):
        raise ReviewConflict("review_decision_invalid", "该审核不支持这个结论。")
    comment = (comment or "").strip()
    if decision in NEEDS_COMMENT and not comment:
        raise ReviewConflict("review_comment_required", "退回时请填写意见。")
    if len(comment) > MAX_COMMENT:
        raise ValueError("The serializer bounds comments")
    return comment


def decide(project, review_id, decision, comment="", *, scheduler=None):
    """Save a decision and release its task. Repeating the saved decision is a no-op."""
    scheduler = scheduler if scheduler is not None else configured_scheduler()
    with transaction.atomic():
        Schedule.objects.select_for_update().get(pk=project.pk)
        review = HumanReview.objects.select_related("task").get(pk=review_id, project=project)
        comment = _validated(review, decision, comment)
        if review.state == HumanReview.State.DECIDED:
            if (review.decision, review.comment) == (decision, comment):
                return review
            raise ReviewConflict("review_decided", "该审核已有其他结论。")
        task = review.task
        if (review.state != HumanReview.State.PENDING or not task.hold_reason
                or task.current_execution_id != review.execution_id):
            raise ReviewConflict("review_stale", "审核对象已过期，请刷新。")
        review.state, review.decision, review.comment = HumanReview.State.DECIDED, decision, comment
        review.decided_at = timezone.now()
        review.save(update_fields=["state", "decision", "comment", "decided_at"])
        scheduler.release_hold(project.pk, task.pk, execution_id=review.execution_id)
        return review


def pending():
    """Pending reviews still holding their task, oldest first."""
    return (
        HumanReview.objects.filter(state=HumanReview.State.PENDING, task__hold_reason__gt="",
                                   project__retired_at__isnull=True)
        .filter(task__current_execution_id=F("execution_id"))
        .select_related("project", "task").order_by("created_at", "pk")
    )


def remind_after():
    return timedelta(seconds=settings.REVIEW_REMIND_AFTER_SECONDS)


def is_overdue(review, now=None):
    return (now or timezone.now()) - review.created_at >= remind_after()


def summary(now=None):
    now = now or timezone.now()
    queue = pending()
    return {
        "pendingCount": queue.count(),
        "overdueCount": queue.filter(created_at__lte=now - remind_after()).count(),
        "remindAfterSeconds": settings.REVIEW_REMIND_AFTER_SECONDS,
    }
