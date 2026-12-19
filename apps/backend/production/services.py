"""Create one managed production graph with immutable position and tool settings."""

from uuid import UUID, uuid4

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from rest_framework.exceptions import ValidationError

from contracts import production_v1 as v1
from scheduler.models import Task
from scheduler.service import StateConflict
from scheduler.worker import configured_scheduler
from studio.positions import production_agents

from . import human_review
from .models import Project
from .tasks import ShortDrama


def _production_settings(review_settings):
    fixed = {
        "positions": production_agents(), "maxShotDurationMs": settings.EPISODE_MAX_SHOT_DURATION_MS,
        "videoSelfCheck": settings.VIDEO_SELF_CHECK,
        "humanReview": human_review.frozen_settings() if review_settings is None else review_settings,
    }
    if settings.IMAGE_FRAME_SIZE is not None:
        try:
            fixed["frameSize"] = v1.validated(v1.ImageResolution, settings.IMAGE_FRAME_SIZE)
        except ValidationError as exc:
            raise ImproperlyConfigured("STUDIO_IMAGE_FRAME_SIZE 必须是视频支持的图片宽高。") from exc
    return fixed


@transaction.atomic
def create_project(idea, *, project_id=None, scheduler=None, review_settings=None):
    """Replay by UUID from the saved inputs, even if the Agent service is offline."""
    inputs = v1.validated(v1.SeriesPlanInput, {"idea": idea})
    project_id = UUID(str(project_id)) if project_id is not None else uuid4()
    existing = Task.objects.filter(schedule_id=project_id, parent__isnull=True).first()
    if existing is not None:
        if (existing.task_type, existing.definition_version) != (ShortDrama.task_type, ShortDrama.definition_version):
            raise StateConflict("该编号已用于其他任务或旧版项目。")
        if review_settings is not None and any(
            review_settings[node] != human_review.enabled(existing.input, node) for node in human_review.NODES
        ):
            raise StateConflict("该编号已用于其他人工审核设置。")
        inputs = {**existing.input, **inputs}
    else:
        inputs.update(_production_settings(review_settings))
    scheduler = scheduler if scheduler is not None else configured_scheduler()
    schedule, root = scheduler.create_schedule(ShortDrama, inputs, schedule_id=project_id)
    project, _ = Project.objects.get_or_create(schedule=schedule, defaults={"idea": inputs["idea"]})
    return project, root
