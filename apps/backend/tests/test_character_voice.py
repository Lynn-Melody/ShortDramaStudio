from base64 import b64encode
from uuid import uuid4

import httpx
import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from media.models import AssetVersion
from media.workflow_outputs import prepare_workflow_outputs
from production.models import Project
from production.services import create_project
from production.tasks import GlobalAssets
from scheduler.models import Dispatch, DispatchKind, Task, TaskState
from scheduler.worker import Worker, configured_scheduler
from studio.agent_workflows import advance_workflow


VOICE = {"title": "林乔", "description": "三十岁的普通话女声，中低音区，语速偏慢，吐字自然清晰，情绪克制。"}


@pytest.mark.django_db(transaction=True)
def test_voice_candidates_wait_for_selection_and_retry_with_a_fresh_batch(settings, monkeypatch, django_user_model):
    settings.VOICE_DESIGN_API_KEY = "test-key"
    settings.STUDIO_MEDIA_BUCKET = "test-media"
    stored = {}
    provider_calls = []

    class Storage:
        def head_object(self, Bucket, Key):
            assert Bucket == "test-media"
            saved = stored[Key]
            return {"ContentLength": len(saved), "ContentType": "audio/mpeg", "ETag": '"test"'}

        def close(self):
            pass

    def design(url, *, json, headers, **options):
        assert url.endswith("/text-to-voice/design")
        assert headers["xi-api-key"] == "test-key"
        assert len(json["text"]) >= 100
        assert json["voice_description"] == VOICE["description"]
        provider_calls.append(json["seed"])
        return httpx.Response(200, json={"previews": [
            {"audio_base_64": b64encode(f"ID3 audition {index}".encode()).decode()}
            for index in (1, 2)
        ]})

    def put(url, *, content, headers, **options):
        assert headers["Content-Type"] == "audio/mpeg"
        stored[url.removeprefix("http://objects/")] = content
        return httpx.Response(200, request=httpx.Request("PUT", url))

    monkeypatch.setattr(httpx, "post", design)
    monkeypatch.setattr(httpx, "put", put)
    monkeypatch.setattr("media.workflow_outputs.storage_client", Storage)
    monkeypatch.setattr("media.uploads.sign_upload", lambda upload, deadline: (
        f"http://objects/{upload.object_key}", {"Content-Type": upload.content_type}, deadline,
    ))

    scheduler = configured_scheduler()
    schedule, root = scheduler.create_schedule(GlobalAssets, {
        "assets": [], "visualGuide": "城市夜景", "voices": [VOICE],
    })
    project = Project.objects.create(schedule=schedule, idea="Voice audition")
    scheduler.set_enabled(schedule.id, True)

    def tick_until(expected):
        for _ in range(20):
            if expected():
                return
            Dispatch.objects.filter(kind=DispatchKind.MANAGED, delivered_at__isnull=True).update(
                available_at=timezone.now(),
            )
            Worker(configured_scheduler(), advance_workflow=advance_workflow,
                   managed_prepare_outputs=prepare_workflow_outputs).tick()
        pytest.fail("Voice workflow did not reach its expected state")

    tick_until(lambda: AssetVersion.objects.count() == 2)
    voice = Task.objects.get(parent=root)
    assert voice.task_type == "character_voice"
    assert root.slots.count() == 1
    assert voice.state == TaskState.RUNNING

    api = APIClient()
    api.force_login(django_user_model.objects.create_user(username="producer"))
    endpoint = f"/api/v1/projects/{project.pk}/tasks/{voice.pk}"
    versions = api.get(f"{endpoint}/outputs").json()["versions"]
    assert len(versions) == 2 and not any(item["adopted"] for item in versions)
    first_execution = versions[0]["executionId"]
    choice = f"{endpoint}/character-voice"
    assert api.post(choice, {"executionId": first_execution, "versionId": str(uuid4())}, format="json").status_code == 409
    assert api.post(choice, {"executionId": first_execution, "versionId": None}, format="json").status_code == 204
    tick_until(lambda: Task.objects.filter(pk=voice.pk, blocked_reason="voice_auditions_rejected").exists())
    assert api.post(f"{endpoint}/retry").status_code == 200

    tick_until(lambda: AssetVersion.objects.count() == 4)
    assert len(provider_calls) == 2
    assert api.post(choice, {"executionId": first_execution, "versionId": versions[0]["id"]},
                    format="json").status_code == 409
    updated = api.get(f"{endpoint}/outputs").json()["versions"]
    selected = next(item for item in updated if item["executionId"] != first_execution)
    entry = {"executionId": selected["executionId"], "versionId": selected["id"]}
    assert api.post(choice, entry, format="json").status_code == 204
    assert api.post(choice, entry, format="json").status_code == 204
    tick_until(lambda: Task.objects.filter(pk=root.pk, state=TaskState.COMPLETED).exists())

    root.refresh_from_db()
    assert root.output["voices"][VOICE["title"]]["versionId"] == selected["id"]
    adopted = [item["id"] for item in api.get(f"{endpoint}/outputs").json()["versions"] if item["adopted"]]
    assert adopted == [selected["id"]]


@pytest.mark.django_db
def test_voice_opt_in_stays_fixed_on_project_replay(settings):
    settings.SERIES_PLAN_AGENTS = {key: str(uuid4()) for key in ("writer", "reviewer", "artDirector")}
    settings.CHARACTER_VOICES = True
    project, initial = create_project("Voice-enabled project")
    assert initial.input["characterVoices"] is True
    settings.CHARACTER_VOICES = False
    _, replayed = create_project("Voice-enabled project", project_id=project.pk)
    assert replayed.input == initial.input
