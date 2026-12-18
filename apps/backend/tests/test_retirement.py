"""Upgrade an actual pre-cutover schema. No production connection or external storage required."""

from datetime import timedelta
from io import StringIO
from uuid import uuid4

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from media.models import AssetItem, AssetVersion, ExecutionUpload
from production import workbench
from production.models import Project, VideoSubmission
from scheduler.models import Execution, Schedule, Task


pytestmark = pytest.mark.django_db(transaction=True)


def old_project(version="2"):
    schedule = Schedule.objects.create(definition_version=version)
    Project.objects.create(schedule=schedule, idea="old", retired_at=timezone.now())
    return Task.objects.create(schedule=schedule, task_type="short_drama", definition_version=version, child_total=0)


def execution_for(task, state):
    return Execution.objects.create(task=task, state=state, snapshot={}, started_at=timezone.now(),
                                    deadline_at=timezone.now() + timedelta(minutes=1))


def remove(task, apply=True):
    out = StringIO()
    call_command("retire_projects", "--project", str(task.schedule_id), apply=apply, stdout=out)
    return out.getvalue()


def test_old_schema_drains_before_retirement():
    # A private search path makes a real fresh install and migration possible even for irreversible migrations.
    schema = f"upgrade_{uuid4().hex}"
    with connection.cursor() as cursor:
        cursor.execute(f"CREATE SCHEMA {schema}")
        cursor.execute(f"SET search_path TO {schema}")
        try:
            executor = MigrationExecutor(connection)
            # Scheduler 0004 and 0005 only add columns that the live models below need.
            before = [("production", "0003_video_submission"), ("scheduler", "0005_execution_provider_reservations")]
            executor.migrate(before)
            apps = executor.loader.project_state(before).apps
            old = Schedule.objects.create(definition_version="1", enabled=True)
            apps.get_model("production", "Project").objects.create(schedule_id=old.pk, idea="legacy")
            root = Task.objects.create(schedule=old, task_type="short_drama", definition_version="1", child_total=0)
            other = Schedule.objects.create(definition_version="1", enabled=True)
            active = execution_for(root, "accepted")
            after = [("production", "0004_retire_old_projects")]
            with pytest.raises(RuntimeError, match="Drain"):
                MigrationExecutor(connection).migrate(after)
            assert Schedule.objects.get(pk=old.pk).enabled
            Execution.objects.filter(pk=active.pk).update(state="succeeded")
            MigrationExecutor(connection).migrate(after)
            assert Project.objects.get(pk=old.pk).retired_at
            assert not Schedule.objects.get(pk=old.pk).enabled
            assert Schedule.objects.get(pk=other.pk).enabled
        finally:
            cursor.execute("SET search_path TO public")
            cursor.execute(f"DROP SCHEMA {schema} CASCADE")


def test_preview_and_delete_one_retired_schedule_only():
    old = old_project()
    other = old_project("1")
    current, _ = workbench.create("New idea")
    user = get_user_model().objects.create_user("owner")
    unrelated = Schedule.objects.create(definition_version="2")
    execution = execution_for(old, "succeeded")
    item = AssetItem.objects.create(project_id=old.schedule_id, asset_key="frame", kind="image", title="Frame")
    upload = ExecutionUpload.objects.create(execution=execution, slot="image", bucket="shared",
                                            object_key="legacy/frame", content_type="image/png", size_bytes=5)
    AssetVersion.objects.create(asset=item, upload=upload, title="Frame", etag="v1")
    assert "legacy/frame" in remove(old, apply=False)
    assert Schedule.objects.filter(pk=old.schedule_id).exists()
    assert list(workbench.projects().values_list("pk", flat=True)) == [current.pk]
    with pytest.raises(CommandError):
        call_command("retire_projects", apply=True)
    with pytest.raises(CommandError):
        remove(Task.objects.get(schedule_id=current.pk))
    remove(old)
    assert not AssetVersion.objects.exists() and not Execution.objects.exists()
    assert set(Schedule.objects.values_list("pk", flat=True)) == {other.schedule_id, current.pk, unrelated.pk}
    assert get_user_model().objects.filter(pk=user.pk).exists()


@pytest.mark.parametrize("case", ["live", "unknown", "video", "enabled", "foreign", "expired"])
def test_unsafe_retirement_is_atomic(case):
    root = old_project()
    if case == "enabled":
        Schedule.objects.filter(pk=root.schedule_id).update(enabled=True)
    elif case == "foreign":
        other = old_project()
        Task.objects.create(schedule_id=other.schedule_id, parent=root, task_type="foreign", definition_version="1",
                            child_total=0)
    else:
        job = execution_for(root, {"live": "queued", "expired": "expired"}.get(case, "failed"))
        if case == "video":
            VideoSubmission.objects.create(execution=job, step="seedance-video", parameters={})
        elif case == "expired":
            Execution.objects.filter(pk=job.pk).update(workflow_accepted_at=timezone.now())
        elif case == "unknown":
            Execution.objects.filter(pk=job.pk).update(provider_requests_reserved=True)
    with pytest.raises(CommandError):
        remove(root)
    assert Project.objects.filter(pk=root.schedule_id).exists()
