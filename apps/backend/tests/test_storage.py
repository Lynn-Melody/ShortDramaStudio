import json
import os
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import boto3
import httpx
import pytest
from botocore import UNSIGNED
from botocore.config import Config
from botocore.exceptions import ClientError
from django.db import connection
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from media import uploads as media_uploads, workflow_outputs
from media.models import AssetItem, AssetVersion, EpisodeDelivery, ExecutionUpload
from media.storage import UploadConflict, storage_client
from production import leaves
from production.models import Episode, Project, Shot
from scheduler.models import DispatchKind, ExecutionState, TaskState
from scheduler.tasks import Completed, Failed, PlanError
from scheduler.worker import Worker, configured_scheduler


@pytest.mark.skipif("STUDIO_S3_ENDPOINT" not in os.environ, reason="requires the development S3 endpoint")
def test_private_development_bucket():
    endpoint = os.environ["STUDIO_S3_ENDPOINT"]
    bucket = os.environ["STUDIO_MEDIA_BUCKET"]
    key = f"tests/{uuid4()}"
    body = b"storage smoke test"
    client = boto3.client(
        "s3",
        endpoint_url=endpoint,
        region_name="us-east-1",
        config=Config(s3={"addressing_style": "path"}),
    )
    anonymous = boto3.client(
        "s3",
        endpoint_url=endpoint,
        region_name="us-east-1",
        config=Config(signature_version=UNSIGNED, s3={"addressing_style": "path"}),
    )
    client.put_object(Bucket=bucket, Key=key, Body=body)
    try:
        with client.get_object(Bucket=bucket, Key=key)["Body"] as result:
            assert result.read() == body
        with pytest.raises(ClientError) as error:
            anonymous.get_object(Bucket=bucket, Key=key)
        assert error.value.response["ResponseMetadata"]["HTTPStatusCode"] == 403
    finally:
        client.delete_object(Bucket=bucket, Key=key)


PRODUCTION_CASES = json.loads(
    (Path(__file__).resolve().parents[3] / "contracts/production-v1.examples.json").read_text(encoding="utf-8")
)["tasks"]


@pytest.fixture
def live_media(settings, transactional_db):
    if not settings.STUDIO_S3_ENDPOINT:
        pytest.skip("requires the development S3 endpoint")
    with httpx.Client(trust_env=False, timeout=5) as http:
        yield http, configured_scheduler()
    uploads = list(ExecutionUpload.objects.values_list("bucket", "object_key"))
    if uploads:
        with closing(storage_client()) as client:
            for bucket, key in uploads:
                client.delete_object(Bucket=bucket, Key=key)


def create_leaf(scheduler, task_class):
    example = PRODUCTION_CASES[task_class.task_type]
    inputs = {**example["input"], **example.get("metadata", {})}
    schedule, task = scheduler.create_schedule(task_class, inputs)
    project = Project.objects.create(schedule=schedule, idea="Media upload integration")
    if "episodeNumber" in inputs:
        episode = Episode.objects.create(
            project=project, number=inputs["episodeNumber"], title="Test episode", outline="Test outline",
        )
        if "shotNumber" in inputs:
            Shot.objects.create(episode=episode, number=inputs["shotNumber"], spec={})
    scheduler.set_enabled(schedule.pk, True)
    return next_execution(scheduler, task)


def next_execution(scheduler, task):
    assert Worker(scheduler).tick()
    task.refresh_from_db()
    return task.current_execution


def accept(scheduler, execution):
    dispatch = scheduler.lease_dispatch([DispatchKind.MANAGED], duration=timedelta(minutes=1))
    assert dispatch.execution_id == execution.pk and scheduler.begin_managed_workflow(dispatch)
    execution.lease = dispatch.lease_id


def submit(scheduler, execution, outcome):
    return scheduler.submit_workflow_result(execution.pk, outcome, managed_lease=execution.lease,
                                             prepare_outputs=workflow_outputs.prepare_workflow_outputs)


def image_result(grant):
    example = PRODUCTION_CASES["shot_image"]["result"]
    return Completed(json.loads(json.dumps(example).replace(example["outputs"][0]["uploadId"], grant["uploadId"])))


def grant_upload(execution, slot, content, content_type):
    grant = media_uploads.authorize_upload(execution, slot=slot, size_bytes=len(content), content_type=content_type)
    signed = parse_qs(urlsplit(grant["url"]).query)
    signed_at = datetime.strptime(signed["X-Amz-Date"][0], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    expires_at = signed_at + timedelta(seconds=int(signed["X-Amz-Expires"][0]))
    assert grant["method"] == "PUT" and grant["expiresAt"] == expires_at
    assert expires_at <= execution.deadline_at
    assert grant["headers"] == {
        "Content-Type": content_type, "Content-Length": str(len(content)), "If-None-Match": "*",
    }
    return grant


def test_private_media_upload_and_registration_are_idempotent(live_media, monkeypatch):
    http, scheduler = live_media
    execution = create_leaf(scheduler, leaves.ShotImage)
    content = b"example frame"
    with pytest.raises(UploadConflict):
        grant_upload(execution, "main", content, "image/png")
    accept(scheduler, execution)
    grant = grant_upload(execution, "main", content, "image/png")
    replay = grant_upload(execution, "main", content, "image/png")
    assert (replay["uploadId"], replay["objectKey"]) == (grant["uploadId"], grant["objectKey"])
    with pytest.raises(UploadConflict):
        grant_upload(execution, "main", content + b"x", "image/png")
    assert ExecutionUpload.objects.count() == 1
    result = image_result(grant)
    descriptor = result.output["outputs"][0]
    with pytest.raises(UploadConflict):
        submit(scheduler, execution, result)
    assert not AssetVersion.objects.exists()
    # A privileged test write bypasses the grant. HEAD must still reject mismatched metadata.
    upload = ExecutionUpload.objects.get(pk=grant["uploadId"])
    with closing(storage_client()) as client:
        client.put_object(Bucket=upload.bucket, Key=upload.object_key, Body=b"wrong", ContentType="image/png")
        with pytest.raises(UploadConflict):
            submit(scheduler, execution, result)
        client.delete_object(Bucket=upload.bucket, Key=upload.object_key)
    assert not AssetVersion.objects.exists()

    unsigned_url = grant["url"].split("?", 1)[0]
    assert http.put(unsigned_url, content=content, headers=grant["headers"]).status_code == 403
    assert http.put(grant["url"], content=content, headers=grant["headers"]).status_code == 200
    assert http.put(grant["url"], content=b"x" * len(content), headers=grant["headers"]).status_code == 412
    assert http.get(unsigned_url).status_code == 403

    verify = workflow_outputs.verify_uploaded_object

    def verify_before_transaction(client, upload):
        assert not connection.in_atomic_block
        return verify(client, upload)

    monkeypatch.setattr(workflow_outputs, "verify_uploaded_object", verify_before_transaction)
    assert submit(scheduler, execution, result) == "applied"
    assert submit(scheduler, execution, result) == "already_processed"
    version = AssetVersion.objects.get()
    shot = Shot.objects.get()
    expected_ref = {"assetKey": descriptor["assetKey"], "kind": "image", "versionId": str(version.pk)}
    assert shot.image == expected_ref
    assert version.asset.shot == shot and version.asset.episode == shot.episode
    assert version.asset.project_id == execution.task.schedule_id
    assert version.upload.execution_id == execution.pk and version.upload.slot == "main"
    assert version.etag
    execution.task.refresh_from_db()
    assert execution.task.state == TaskState.COMPLETED and execution.task.output["image"] == expected_ref


def test_upload_cannot_be_claimed_by_other_slot_project_or_execution(live_media):
    _, scheduler = live_media
    first = create_leaf(scheduler, leaves.ShotImage)
    accept(scheduler, first)
    grant = grant_upload(first, "other", b"image", "image/png")
    with pytest.raises(ValidationError):
        submit(scheduler, first, image_result(grant))
    grant = grant_upload(first, "main", b"image", "image/png")
    second_project = create_leaf(scheduler, leaves.ShotImage)
    accept(scheduler, second_project)
    with pytest.raises(ValidationError):
        submit(scheduler, second_project, image_result(grant))
    assert submit(scheduler, first, Failed("test_failure")) == "applied"
    scheduler.retry(first.task.schedule_id, first.task_id)
    newer = next_execution(scheduler, first.task)
    accept(scheduler, newer)
    assert newer.pk != first.pk
    with pytest.raises(ValidationError):
        submit(scheduler, newer, image_result(grant))
    newer.deadline_at = timezone.now() - timedelta(seconds=1)
    newer.save(update_fields=["deadline_at"])
    with pytest.raises(UploadConflict):
        grant_upload(newer, "main", b"image", "image/png")
    assert not AssetVersion.objects.exists()


def test_upload_signature_is_withheld_if_execution_finishes_during_signing(live_media, monkeypatch):
    _, scheduler = live_media
    execution = create_leaf(scheduler, leaves.ShotImage)
    accept(scheduler, execution)
    sign = media_uploads.sign_upload

    def finish_before_signing(upload, deadline_at):
        assert not connection.in_atomic_block
        assert submit(scheduler, execution, Failed("test_failure")) == "applied"
        return sign(upload, deadline_at)

    monkeypatch.setattr(media_uploads, "sign_upload", finish_before_signing)
    with pytest.raises(UploadConflict):
        grant_upload(execution, "main", b"image", "image/png")
    execution.refresh_from_db()
    assert execution.state == ExecutionState.FAILED


def test_delivery_registration_rolls_back_with_workflow_completion(live_media, monkeypatch):
    http, scheduler = live_media
    execution = create_leaf(scheduler, leaves.EpisodeEdit)
    accept(scheduler, execution)
    with pytest.raises(ValidationError):
        grant_upload(execution, "extra", b"x", "video/mp4")
    content_types = {"video": "video/mp4", "subtitles": "text/vtt", "timeline": "application/json"}
    outputs = []
    for descriptor in PRODUCTION_CASES["episode_edit"]["result"]["outputs"]:
        content = f"fixture {descriptor['slot']}".encode()
        grant = grant_upload(execution, descriptor["slot"], content, content_types[descriptor["slot"]])
        assert http.put(grant["url"], content=content, headers=grant["headers"]).status_code == 200
        outputs.append({**descriptor, "uploadId": grant["uploadId"]})
    result = Completed({"data": {}, "outputs": outputs})
    original = leaves.EpisodeEdit.workflow_completion_handler

    def fail_in_completion(execution, output, recorded):
        original(execution, output, recorded)
        assert connection.in_atomic_block
        assert EpisodeDelivery.objects.filter(execution=execution).exists()
        assert Episode.objects.get().deliveries
        raise PlanError("force rollback after domain writes")

    with monkeypatch.context() as patch:
        patch.setattr(leaves.EpisodeEdit, "workflow_completion_handler", staticmethod(fail_in_completion))
        with pytest.raises(PlanError, match="force rollback"):
            submit(scheduler, execution, result)
    execution.refresh_from_db()
    assert execution.state == ExecutionState.ACCEPTED and execution.result is None
    assert not Episode.objects.get().deliveries
    assert not AssetItem.objects.exists() and not AssetVersion.objects.exists() and not EpisodeDelivery.objects.exists()

    assert submit(scheduler, execution, result) == "applied"
    assert submit(scheduler, execution, result) == "already_processed"
    delivery = EpisodeDelivery.objects.get(execution=execution)
    refs = delivery.episode.deliveries
    assert set(refs) == set(content_types)
    for slot, reference in refs.items():
        version = getattr(delivery, slot)
        assert reference == {"assetKey": version.asset.asset_key, "kind": slot, "versionId": str(version.pk)}
        assert version.upload.slot == slot and version.asset.episode == delivery.episode
    assert AssetVersion.objects.count() == 3


def test_workbench_preview_signs_short_reads_of_registered_versions(live_media, settings, django_user_model):
    http, scheduler = live_media
    execution = create_leaf(scheduler, leaves.EpisodeEdit)
    accept(scheduler, execution)
    content_types = {"video": "video/mp4", "subtitles": "text/vtt", "timeline": "application/json"}
    outputs = []
    for descriptor in PRODUCTION_CASES["episode_edit"]["result"]["outputs"]:
        content = f"preview {descriptor['slot']}".encode()
        grant = grant_upload(execution, descriptor["slot"], content, content_types[descriptor["slot"]])
        assert http.put(grant["url"], content=content, headers=grant["headers"]).status_code == 200
        outputs.append({**descriptor, "uploadId": grant["uploadId"]})
    result = Completed({"data": {}, "outputs": outputs})
    assert submit(scheduler, execution, result) == "applied"

    # The test process reaches storage at the API endpoint; browsers use STUDIO_S3_BROWSER_ENDPOINT.
    settings.STUDIO_S3_BROWSER_ENDPOINT = settings.STUDIO_S3_ENDPOINT
    workbench = APIClient()
    workbench.force_login(django_user_model.objects.create_user("preview-reader"))
    project = f"/api/v1/projects/{execution.task.schedule_id}"
    [group] = workbench.get(f"{project}/deliveries").json()["results"]
    [delivery] = group["deliveries"]
    for slot, content_type in content_types.items():
        version = delivery[slot]
        preview = workbench.get(f"{project}/asset-versions/{version['id']}/preview").json()
        response = http.get(preview["url"])
        assert response.status_code == 200 and response.content == f"preview {slot}".encode()
        assert response.headers["content-type"] == content_type == preview["contentType"]
        assert response.headers["cache-control"] == "private, no-store"
        assert http.get(preview["url"].split("?", 1)[0]).status_code == 403
    other = create_leaf(scheduler, leaves.EpisodeEdit).task.schedule_id
    assert workbench.get(
        f"/api/v1/projects/{other}/asset-versions/{delivery['video']['id']}/preview",
    ).status_code == 404
