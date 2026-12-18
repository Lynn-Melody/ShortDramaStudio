"""Workbench reads for the cross-project human review queue."""

from django.utils import timezone

from media.models import ExecutionUpload
from media.storage import sign_preview
from studio.pagination import Key, paginate

from . import human_review
from .models import HumanReview
from .workbench import project_name


REVIEW_KEYS = (Key("created_at", "datetime"), Key("pk", "uuid"))
KIND_TITLES = {
    HumanReview.Kind.SERIES_STORY: "全剧故事定稿",
    HumanReview.Kind.CHARACTER_FRONT: "人物正面基准",
    HumanReview.Kind.IMAGE_REVIEW_OVERRIDE: "成图审核裁决",
}
COSTLY = frozenset(human_review.NEEDS_COMMENT)


def _number(review, key):
    value = review.task.input.get(key, review.subject.get(key))
    return value if type(value) is int else None


def _title(review):
    label = KIND_TITLES[review.kind]
    name = review.context.get("title") or (review.task.input.get("asset") or {}).get("title")
    if review.kind == HumanReview.Kind.SERIES_STORY or not name:
        return label
    return f"{label} · {name}"


def _item(review, now):
    return {
        "id": review.pk,
        "projectId": review.project_id,
        "projectName": project_name(review.project),
        "taskId": review.task_id,
        "kind": review.kind,
        "title": _title(review),
        "episodeNumber": _number(review, "episodeNumber"),
        "shotNumber": _number(review, "shotNumber"),
        "round": review.round,
        "createdAt": review.created_at,
        "overdue": human_review.is_overdue(review, now),
    }


def review_list(*, project_id=None, kind=None, cursor, limit):
    queue = human_review.pending()
    if project_id is not None:
        queue = queue.filter(project_id=project_id)
    if kind is not None:
        queue = queue.filter(kind=kind)
    page, next_cursor = paginate(queue, REVIEW_KEYS, cursor=cursor, limit=limit)
    now = timezone.now()
    return {"results": [_item(review, now) for review in page], "nextCursor": next_cursor}


def get_review(review_id):
    """Raise HumanReview.DoesNotExist outside active projects."""
    return HumanReview.objects.select_related("project", "project__schedule", "task").get(
        pk=review_id, project__retired_at__isnull=True,
    )


def _image(review):
    upload_id = review.subject.get("uploadId")
    if not upload_id:
        return None
    upload = ExecutionUpload.objects.filter(
        pk=upload_id, execution__task__schedule_id=review.project_id,
    ).first()
    if upload is None:
        return None
    url, expires_at = sign_preview(upload)
    return {"uploadId": upload.pk, "url": url, "expiresAt": expires_at, "contentType": upload.content_type}


def _state(review):
    if review.state != HumanReview.State.PENDING:
        return review.state
    task = review.task
    holding = task.hold_reason and task.current_execution_id == review.execution_id
    return review.state if holding else HumanReview.State.SUPERSEDED


def review_detail(review):
    context = review.context
    allowed = list(human_review.allowed_decisions(review))
    return {
        **_item(review, timezone.now()),
        "state": _state(review),
        "decision": review.decision or None,
        "comment": review.comment or None,
        "projectPaused": not review.project.schedule.enabled,
        "allowedDecisions": allowed,
        "costlyDecisions": [decision for decision in allowed if decision in COSTLY],
        "image": _image(review),
        "story": context.get("story"),
        "prompt": context.get("prompt"),
        "checks": context.get("checks") or [],
        "aiReview": context.get("aiReview"),
        "history": context.get("history") or [],
        "previousComment": context.get("previousComment"),
    }


def summary():
    return human_review.summary()
