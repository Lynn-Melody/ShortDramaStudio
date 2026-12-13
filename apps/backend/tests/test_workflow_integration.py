from datetime import timedelta
from uuid import uuid4

import pytest
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.test import APIClient

from media.models import AssetItem, AssetVersion, ExecutionUpload
from production.services import create_project
from scheduler.models import DispatchKind, Task
from scheduler.tasks import Failed
from scheduler.service import PROVIDER_CHECK
from scheduler.worker import Worker, configured_scheduler


pytestmark = pytest.mark.django_db(transaction=True)


def identity(execution):
    return {
        "projectId": str(execution.task.schedule_id), "taskId": str(execution.task_id),
        "executionId": str(execution.id), "schemaVersion": "1",
    }


def endpoint(execution, action):
    return f"/internal/v1/executions/{execution.id}/{action}"


def scope(execution):
    return {key: value for key, value in identity(execution).items() if key != "executionId"}


def advance(scheduler):
    worker = Worker(scheduler)
    for _ in range(30):
        if not worker.tick():
            return
    pytest.fail("Worker did not reach idle")


@pytest.fixture
def clients(settings):
    settings.WORKFLOW_VERIFIER_TOKEN = "verification-token"
    workflow = APIClient(HTTP_AUTHORIZATION="Bearer workflow-token")
    verifier = APIClient(HTTP_AUTHORIZATION="Bearer verification-token")
    return workflow, verifier


@pytest.fixture
def pending():
    scheduler = configured_scheduler()
    project, _ = create_project("Night Service")
    scheduler.set_enabled(project.pk, True)
    advance(scheduler)
    task = Task.objects.get(schedule_id=project.pk, task_type="series_story")
    return project, task.current_execution, scheduler


def accept(execution):
    scheduler = configured_scheduler()
    dispatch = scheduler.lease_dispatch([DispatchKind.MANAGED], duration=timedelta(minutes=1))
    assert dispatch.execution_id == execution.pk and scheduler.begin_managed_workflow(dispatch)
    return dispatch.lease_id


def test_agent_execution_credentials_and_late_job_registration(pending, clients, settings):
    _, execution, scheduler = pending
    workflow, verifier = clients
    settings.AGENT_PLATFORM_TOKEN = "agent-platform-token"
    agent = APIClient(HTTP_AUTHORIZATION="Bearer agent-platform-token")
    context = endpoint(execution, "agent-context")
    assert agent.get(context, scope(execution)).status_code == 404
    assert agent.post(endpoint(execution, "accept"), identity(execution), format="json").status_code == 404
    lease = accept(execution)
    assert workflow.get(context, scope(execution)).status_code == 401
    assert verifier.get(context, scope(execution)).status_code == 401
    assert agent.get(context, {**scope(execution), "projectId": str(uuid4())}).status_code == 404
    context_response = agent.get(context, scope(execution)).json()
    assert context_response["active"] and context_response["fixedInput"] == {"idea": "Night Service"}
    assert context_response["inputRefs"] == []
    assert agent.post(endpoint(execution, "agent-input-reads"), {
        **identity(execution), "versionId": str(uuid4()),
    }, format="json").status_code == 404
    assert agent.post(endpoint(execution, "result"), identity(execution), format="json").status_code == 404
    assert agent.get(endpoint(execution, "provider-check"), scope(execution)).status_code == 401
    registration = {**identity(execution), "provider": "fixed", "jobId": "job-1"}
    assert agent.put(endpoint(execution, "provider-jobs/workflow-key"), registration, format="json").status_code == 403
    url = endpoint(execution, "provider-jobs/agent:123")
    assert workflow.put(url, registration, format="json").status_code == 401
    execution.deadline_at = timezone.now() - timedelta(seconds=1)
    execution.save(update_fields=["deadline_at"])
    scheduler.reap_one()
    assert not agent.get(context, scope(execution)).json()["active"]
    assert agent.put(url, registration, format="json").status_code == 204
    assert agent.put(url, registration, format="json").status_code == 204
    assert verifier.get(endpoint(execution, "provider-check"), scope(execution)).json()["jobs"] == [
        {"stepKey": "agent:123", "provider": "fixed", "jobId": "job-1"},
    ]

def test_agent_input_read_is_fixed_scoped_and_capped_by_execution_deadline(pending, clients, settings, monkeypatch):
    project, execution, _ = pending
    workflow, _ = clients
    settings.AGENT_PLATFORM_TOKEN = "agent-storage-token"
    settings.STUDIO_MEDIA_BUCKET = "studio-test"
    settings.STUDIO_S3_ENDPOINT = "http://minio:9000"
    settings.STUDIO_S3_BROWSER_ENDPOINT = "http://127.0.0.1:19000"
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "fixture-key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "fixture-secret")
    agent = APIClient(HTTP_AUTHORIZATION="Bearer agent-storage-token")
    asset = AssetItem.objects.create(project=project, asset_key="mei", kind="character", title="Mei")
    upload = ExecutionUpload.objects.create(
        execution=execution, slot="mei", bucket="studio-test", object_key="input/mei.png",
        content_type="image/png", size_bytes=10,
    )
    version = AssetVersion.objects.create(asset=asset, upload=upload, title="Mei", etag="etag")
    ref = {"assetKey": "mei", "kind": "character", "versionId": str(version.pk)}
    dispatch = execution.dispatches.get(kind=DispatchKind.MANAGED)
    dispatch.payload["input"]["inputRefs"] = [ref]
    dispatch.save(update_fields=["payload"])
    lease = accept(execution)
    assert agent.get(endpoint(execution, "agent-context"), scope(execution)).json()["inputRefs"] == [ref]

    endpoint_url = endpoint(execution, "agent-input-reads")
    body = {**identity(execution), "versionId": str(version.pk)}
    assert agent.post(endpoint_url, {**body, "projectId": str(uuid4())}, format="json").status_code == 404
    execution.deadline_at = timezone.now() + timedelta(seconds=30)
    execution.save(update_fields=["deadline_at"])
    response = agent.post(endpoint_url, body, format="json")
    assert response.status_code == 200, response.json()
    grant = response.json()
    assert grant["url"].startswith("http://minio:9000/") and grant["method"] == "GET"
    assert timezone.now() < parse_datetime(grant["expiresAt"]) <= execution.deadline_at
    execution.deadline_at = timezone.now() - timedelta(seconds=1)
    execution.save(update_fields=["deadline_at"])
    assert agent.post(endpoint_url, body, format="json").status_code == 409

def test_agent_provider_reservation_blocks_failed_workflow_retry_and_allows_late_job(pending, clients, settings):
    _, execution, scheduler = pending
    workflow, verifier = clients
    settings.AGENT_PLATFORM_TOKEN = "agent-platform-token"
    agent = APIClient(HTTP_AUTHORIZATION="Bearer agent-platform-token")
    identity_body = identity(execution)
    context_url = endpoint(execution, "agent-context")
    lease = accept(execution)
    assert workflow.post(context_url, identity_body, format="json").status_code == 401
    assert agent.get(context_url, scope(execution)).json()["active"]
    execution.refresh_from_db()
    assert not execution.provider_requests_reserved
    assert agent.post(context_url, identity_body, format="json").json()["active"]
    assert agent.post(context_url, identity_body, format="json").json()["active"]
    assert scheduler.submit_workflow_result(execution.pk, Failed("provider_busy"), managed_lease=lease) == "applied"
    execution.task.refresh_from_db()
    assert execution.task.blocked_reason == PROVIDER_CHECK and execution.task.retry_at is None
    assert scheduler.claim_next() is None
    assert not agent.post(context_url, identity_body, format="json").json()["active"]

    check_url = endpoint(execution, "provider-check")
    before = verifier.get(check_url, scope(execution)).json()
    assert before == {"pending": True, "agentRequestsReserved": True, "jobs": []}
    registration = {"provider": "model-provider", "jobId": "known-late"}
    late_job_url = endpoint(execution, "provider-jobs/agent:attempt")
    assert workflow.put(endpoint(execution, "provider-jobs/render"), {**identity_body, **registration},
                        format="json").status_code == 401
    assert agent.put(late_job_url, {**identity_body, **registration}, format="json").status_code == 204
    confirmation = {**identity_body, "workflowStopped": True, "requestsSettled": True, "jobsInactive": True}
    assert verifier.post(check_url, {**confirmation, "jobs": []}, format="json").status_code == 409
    after = verifier.get(check_url, scope(execution)).json()
    assert after["jobs"] == [{"stepKey": "agent:attempt", **registration}]
    assert verifier.post(check_url, {**confirmation, "jobs": after["jobs"]}, format="json").status_code == 204
    execution.task.refresh_from_db()
    assert execution.task.blocked_reason == "" and execution.task.retry_at is not None
    late_again = endpoint(execution, "provider-jobs/agent:second-attempt")
    assert agent.put(late_again, {**identity_body, **registration}, format="json").status_code == 204
    execution.task.refresh_from_db()
    assert execution.task.blocked_reason == PROVIDER_CHECK and execution.task.retry_at is None
    assert verifier.post(check_url, {**confirmation, "jobs": after["jobs"]}, format="json").status_code == 409
