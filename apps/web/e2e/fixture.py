"""Browser-test fixture, piped to `manage.py shell` in the API environment.

Use only with the isolated Compose override. The worker runs local decisions, and this fixture
leases managed dispatches for one test project without submitting anything to a provider.
"""

import os
from datetime import timedelta
from uuid import uuid4

import httpx
from django.conf import settings
from django.db import transaction
from django.utils import timezone
import struct
import sys
import zlib
from contextlib import closing
from pathlib import Path

# The shell runs from the repository root (or /workspace in the API container).
sys.path.insert(0, str(Path("apps/backend/tests").resolve()))

from django.contrib.auth import get_user_model  # noqa: E402

from media.uploads import authorize_upload  # noqa: E402
from media.storage import storage_client  # noqa: E402
from media.workflow_outputs import prepare_workflow_outputs  # noqa: E402
from scheduler.models import Dispatch, DispatchKind, Execution, ExecutionState, Task, TaskState  # noqa: E402
from scheduler.tasks import Failed  # noqa: E402
from scheduler.worker import configured_scheduler  # noqa: E402
from professional_sample import prepare_sample  # noqa: E402

USERNAME = "e2e-director"
PASSWORD = "e2e-studio-password"


def _png(width):
    """A transparent width x 1 PNG, so test versions differ in their decoded width."""
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    header = struct.pack(">IIBBBBB", width, 1, 8, 6, 0, 0, 0)
    signature = bytes([0x89]) + b'PNG' + bytes([13, 10, 26, 10])
    row = bytes(1 + 4 * width)  # filter byte, then transparent RGBA pixels
    return signature + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(row)) + chunk(b"IEND", b"")


# The adopted ("chosen") image is 1x1; the candidate version is 2x1.
PNG, PNG2 = _png(1), _png(2)
BODIES = {
    "image/png": PNG, "audio/mpeg": b"ID3 fixture audio", "video/mp4": b"fixture video",
    "text/vtt": b"WEBVTT\n\n00:00.000 --> 00:01.000\nWait!\n", "application/json": b'{"shots": []}',
}
CONTENT_TYPES = {
    "character": "image/png", "scene": "image/png", "prop": "image/png", "image": "image/png",
    "audio": "audio/mpeg", "video": "video/mp4", "subtitles": "text/vtt", "timeline": "application/json",
}


def ensure_user():
    with httpx.Client(base_url=settings.AGENT_SERVICE_URL + "/internal/v1/manage/", trust_env=False,
                      headers={"Authorization": "Bearer " + settings.AGENT_MANAGEMENT_TOKEN}) as client:
        agents = client.get("agents").raise_for_status().json()["items"]
        assert len(agents) == 9
        for agent in agents:
            if agent["role"] == "sound_director":
                continue
            path = f"agents/{agent['id']}"
            if agent["modelId"] != "browser":
                client.patch(path, json={"configVersion": agent["configVersion"], "modelId": "browser"}).raise_for_status()
            if agent["status"] != "started":
                client.post(path + "/start").raise_for_status()
    user, _ = get_user_model().objects.get_or_create(username=USERNAME)
    user.set_password(PASSWORD)
    user.save()
    return {"username": USERNAME, "password": PASSWORD}


def _upload(execution, outputs):
    with closing(storage_client()) as client:
        for item in outputs:
            content_type = CONTENT_TYPES[item["kind"]]
            # Candidate slots get distinct bytes so a test can tell versions apart; PNGs differ in width.
            body = BODIES[content_type] if content_type != "image/png" else (PNG if item["slot"] != "candidate" else PNG2)
            grant = authorize_upload(execution, slot=item["slot"], size_bytes=len(body), content_type=content_type)
            upload = execution.uploads.get(pk=grant["uploadId"])
            client.put_object(Bucket=upload.bucket, Key=upload.object_key, Body=body, ContentType=content_type)
            yield item["uploadId"], grant["uploadId"]
            item["uploadId"] = grant["uploadId"]


def advance(project_id, task_types=None, fail=None):
    """Answer every dispatched workflow of the project once, optionally limited to task types."""
    scheduler = configured_scheduler()
    done = []
    dispatches = Dispatch.objects.filter(
        kind=DispatchKind.MANAGED, delivered_at=None, execution__task__schedule_id=project_id,
        execution__state=ExecutionState.ACCEPTED, lease_id=None,
    )
    if task_types:
        dispatches = dispatches.filter(execution__task__task_type__in=task_types)
    for pk in list(dispatches.values_list("pk", flat=True)):
        with transaction.atomic():
            dispatch = dispatches.select_for_update().select_related("execution__task").get(pk=pk)
            dispatch.lease_id = uuid4()
            dispatch.lease_until = timezone.now() + timedelta(minutes=1)
            dispatch.save(update_fields=["lease_id", "lease_until"])
            if not scheduler.begin_managed_workflow(dispatch):
                raise RuntimeError("Managed fixture lease was rejected")
        execution = dispatch.execution
        task = execution.task
        if fail == task.task_type:
            outcome = Failed("fixture_rejected", "The fixture rejected this request")
        else:
            outcome = prepare_sample(dispatch)
            for old_id, new_id in _upload(execution, outcome.output.get("outputs", [])):
                for records in outcome.output["data"].get("imageProduction", {}).values():
                    for record in records:
                        if record.get("uploadId") == old_id:
                            record["uploadId"] = new_id
        status = scheduler.submit_workflow_result(
            execution.pk, outcome, managed_lease=dispatch.lease_id, prepare_outputs=prepare_workflow_outputs,
        )
        assert status == "applied"
        done.append({"taskType": task.task_type, "status": status})
    return done


def state(project_id):
    """Read-only snapshot: running task types and how many executions the project has had."""
    tasks = Task.objects.filter(schedule_id=project_id)
    return {
        "running": sorted(set(tasks.filter(state=TaskState.RUNNING).values_list("task_type", flat=True))),
        "rootState": tasks.get(parent__isnull=True).state,
        "executions": Execution.objects.filter(task__schedule_id=project_id).count(),
    }


def run(command):
    if os.getenv("STUDIO_BROWSER_FIXTURE") != "1":
        raise RuntimeError("Start the isolated compose.e2e.yaml stack first.")
    action = command["action"]
    if action == "user":
        return ensure_user()
    if action == "advance":
        return {"done": advance(command["projectId"], command.get("taskTypes"), command.get("fail")),
                **state(command["projectId"])}
    if action == "state":
        return state(command["projectId"])
    raise ValueError(f"Unknown fixture action {action!r}")
