from uuid import uuid4

import httpx
import pytest
from botocore.exceptions import ClientError
from django.utils import timezone
from rest_framework.test import APIClient

from media.models import AssetVersion
from media.workflow_outputs import prepare_workflow_outputs
from production.character_voice import _design_voice
from production.models import Project
from production.services import create_project
from production.tasks import GlobalAssets
from scheduler.models import Dispatch, DispatchKind, Task, TaskState
from scheduler.service import PROVIDER_CHECK
from scheduler.worker import DeliveryError, Worker, configured_scheduler
from studio.agent_workflows import advance_workflow


VOICE = {"title": "林乔", "description": "三十岁的普通话女声，中低音区，语速偏慢，吐字自然清晰，情绪克制。"}


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("first_upload", ["success", "lost_response", "no_object"])
def test_voice_candidates_wait_for_selection_and_retry_with_a_fresh_batch(
    first_upload, settings, monkeypatch, django_user_model,
):
    settings.MINIMAX_API_KEY = "test-key"
    settings.STUDIO_MEDIA_BUCKET = "test-media"
    stored = {}
    provider_calls = []

    class Storage:
        def head_object(self, Bucket, Key):
            assert Bucket == "test-media"
            if Key not in stored:
                raise ClientError({"ResponseMetadata": {"HTTPStatusCode": 404}}, "HeadObject")
            saved = stored[Key]
            return {"ContentLength": len(saved), "ContentType": "audio/mpeg", "ETag": '"test"'}

        def close(self):
            pass

    def design(url, *, json, headers, **options):
        assert url == "https://api.minimax.cn/v1/voice_design"
        assert headers == {"Authorization": "Bearer test-key"} and not options["trust_env"]
        assert set(json) == {"prompt", "preview_text"}
        assert 100 <= len(json["preview_text"]) <= 500
        assert json["prompt"] == VOICE["description"]
        provider_calls.append(json)
        return httpx.Response(200, json={
            "base_resp": {"status_code": 0}, "trial_audio": f"ID3 audition {len(provider_calls)}".encode().hex(),
        })

    def put(url, *, content, headers, **options):
        assert headers["Content-Type"] == "audio/mpeg"
        if first_upload == "no_object":
            raise httpx.ReadTimeout("The audition could not be uploaded")
        stored[url.removeprefix("http://objects/")] = content
        if first_upload == "lost_response" and len(provider_calls) == 1:
            raise httpx.ReadTimeout("The upload completed but the response was lost")
        return httpx.Response(200, request=httpx.Request("PUT", url))

    monkeypatch.setattr(httpx, "post", design)
    monkeypatch.setattr(httpx, "put", put)
    monkeypatch.setattr("media.workflow_outputs.storage_client", Storage)
    monkeypatch.setattr("production.character_voice.storage_client", Storage)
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

    if first_upload == "no_object":
        tick_until(lambda: Task.objects.filter(parent=root, blocked_reason=PROVIDER_CHECK).exists())
        task = Task.objects.get(parent=root)
        assert task.current_execution.result["error_code"] == "voice_design_submit_unknown"
        assert len(provider_calls) == 1 and not stored
        return

    tick_until(lambda: len(stored) == 1)
    assert len(provider_calls) == 1 and AssetVersion.objects.count() == 0
    dispatch = Dispatch.objects.get(kind=DispatchKind.MANAGED, payload__name="character_voice")
    if first_upload == "success":
        assert len(dispatch.payload["checkpoint"]["candidates"]) == 1
        # Simulate a worker losing its checkpoint after the private upload succeeded.
        dispatch.payload["checkpoint"] = {}
        dispatch.save(update_fields=["payload"])
    tick_until(lambda: AssetVersion.objects.count() == 2)
    assert len(provider_calls) == 2 and len(stored) == 2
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
    assert len(provider_calls) == 4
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


@pytest.mark.parametrize(("result", "code"), [
    ({"base_resp": {"status_code": 1004}}, "voice_design_minimax_1004"),
    ({"base_resp": {"status_code": 0}, "trial_audio": "invalid hex"}, "voice_design_invalid_audio"),
    ({"base_resp": {"status_code": 0}, "trial_audio": "52494646"}, "voice_design_invalid_audio"),
])
def test_minimax_response_errors_are_terminal(settings, monkeypatch, result, code):
    settings.MINIMAX_API_KEY = "test-key"
    monkeypatch.setattr(httpx, "post", lambda *args, **kwargs: httpx.Response(200, json=result))

    with pytest.raises(DeliveryError) as failure:
        _design_voice(VOICE["description"])
    assert failure.value.code == code and not failure.value.retryable


@pytest.mark.django_db
def test_voice_opt_in_stays_fixed_on_project_replay(settings):
    settings.SERIES_PLAN_AGENTS = {key: str(uuid4()) for key in ("writer", "reviewer", "artDirector")}
    settings.CHARACTER_VOICES = True
    project, initial = create_project("Voice-enabled project")
    assert initial.input["characterVoices"] is True
    settings.CHARACTER_VOICES = False
    _, replayed = create_project("Voice-enabled project", project_id=project.pk)
    assert replayed.input == initial.input
