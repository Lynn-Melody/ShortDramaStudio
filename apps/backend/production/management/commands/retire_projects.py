"""Remove a verified, retired studio schedule. Preserve objects and the separate Agent audit history."""

import json
from uuid import UUID

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from media.models import AssetItem, AssetVersion, EpisodeDelivery, ExecutionUpload
from production.models import CharacterVoiceDecision, Project, VideoSubmission
from scheduler.models import ChildSlot, Dependency, Dispatch, Execution, Schedule, Task, TaskWait
from scheduler.service import PROVIDER_CHECK


def check_scope(pk):
    """Refuse inconsistent cross-schedule links before Django follows a CASCADE or SET_NULL."""
    edges = (
        (Task, "schedule", "parent__schedule"),
        (Task, "schedule", "current_execution__task__schedule"),
        (Dependency, "task__schedule", "prerequisite__schedule"),
        (ChildSlot, "parent__schedule", "child__schedule"),
        (TaskWait, "task__schedule", "slot__parent__schedule"),
        (AssetItem, "project", "episode__project"),
        (AssetItem, "project", "shot__episode__project"),
        (AssetVersion, "asset__project", "upload__execution__task__schedule"),
        (EpisodeDelivery, "episode__project", "execution__task__schedule"),
        (CharacterVoiceDecision, "execution__task__schedule", "version__asset__project"),
        *((EpisodeDelivery, "episode__project", f"{slot}__asset__project")
          for slot in ("video", "subtitles", "timeline")),
    )
    for model, left, right in edges:
        rows = model.objects.filter(**{f"{right}__isnull": False})
        if rows.filter(Q(**{left: pk}) ^ Q(**{right: pk})).exists():
            raise CommandError(f"Cross-project {model.__name__} link. Nothing removed.")


def check_jobs(pk):
    executions = Execution.objects.filter(task__schedule_id=pk)
    if (executions.exclude(state__in=("succeeded", "failed", "expired")).exists()
            or Task.objects.filter(schedule_id=pk).filter(Q(state="running") | Q(blocked_reason=PROVIDER_CHECK)).exists()
            or Dispatch.objects.filter(execution__in=executions, lease_until__gt=timezone.now()).exists()):
        raise CommandError("Active execution, dispatch lease or pending provider check.")
    unresolved = executions.exclude(state="succeeded").filter(provider_jobs_checked_at__isnull=True)
    if (unresolved.filter(Q(provider_requests_reserved=True) | ~Q(provider_jobs={})
                          | Q(state="expired", workflow_accepted_at__isnull=False)).exists()
            or VideoSubmission.objects.filter(execution__in=unresolved).exists()):
        raise CommandError("Unresolved provider jobs or video submission.")


class Command(BaseCommand):
    help = "Preview retired projects. Pass one --project UUID and --apply to remove its database rows."

    def add_arguments(self, parser):
        parser.add_argument("--project", type=UUID)
        parser.add_argument("--apply", action="store_true")

    @transaction.atomic
    def handle(self, *args, **options):
        retired = Project.objects.filter(retired_at__isnull=False)
        pk = options["project"]
        if not pk:
            if options["apply"]:
                raise CommandError("--apply requires one --project UUID")
            for project_id in retired.values_list("pk", flat=True):
                self.stdout.write(str(project_id))
            return
        schedule = Schedule.objects.select_for_update().filter(pk=pk).first()
        if (not schedule or schedule.enabled or schedule.definition_version not in ("1", "2")
                or not retired.select_for_update().filter(pk=pk).exists()
                or not Task.objects.filter(schedule_id=pk, parent=None, task_type="short_drama",
                                           definition_version=schedule.definition_version).exists()):
            raise CommandError("Expected a retired and disabled legacy studio project.")
        check_jobs(pk)
        check_scope(pk)
        uploads = ExecutionUpload.objects.filter(execution__task__schedule_id=pk)
        self.stdout.write(json.dumps({
            "project": str(pk), "tasks": schedule.tasks.count(),
            "retainedObjects": list(uploads.values("bucket", "object_key")),
        }))
        if options["apply"]:
            count, _ = schedule.delete()
            self.stdout.write(f"Removed {count} database rows.")
