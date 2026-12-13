from django.db import migrations, models
from django.utils import timezone


def retire(apps, schema_editor):
    Project = apps.get_model("production", "Project")
    Schedule = apps.get_model("scheduler", "Schedule")
    Execution = apps.get_model("scheduler", "Execution")
    Task = apps.get_model("scheduler", "Task")
    roots = Task.objects.filter(parent__isnull=True, task_type="short_drama",
                                definition_version__in=("1", "2"), definition_version=models.F("schedule__definition_version"))
    old = Schedule.objects.filter(pk__in=roots.values("schedule_id")).filter(pk__in=Project.objects.values("pk"))
    ids = list(old.select_for_update().values_list("pk", flat=True))
    if Execution.objects.filter(task__schedule_id__in=ids, state__in=("queued", "accepted")).exists():
        raise RuntimeError("Drain active studio executions and reconcile provider jobs before upgrading.")
    Schedule.objects.filter(pk__in=ids).update(enabled=False)
    Project.objects.filter(pk__in=ids).update(retired_at=timezone.now())


class Migration(migrations.Migration):
    dependencies = [("production", "0003_video_submission"), ("scheduler", "0003_managed_workflow")]
    operations = [
        migrations.AddField("project", "retired_at", models.DateTimeField(null=True, editable=False)),
        migrations.RunPython(retire),
    ]
