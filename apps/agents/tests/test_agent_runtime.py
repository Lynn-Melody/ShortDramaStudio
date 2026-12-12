import json
from base64 import b64decode
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import httpx
import pytest
from django.db import connection, connections
from django.utils import timezone
from drf_spectacular.generators import SchemaGenerator
from drf_spectacular.renderers import OpenApiYamlRenderer
from jsonschema import Draft202012Validator
from rest_framework.test import APIClient

from agent_service import image_producer, intake, queue
from agent_service.adapters import Evidence, FixedAdapter
from agent_service.models import Attempt, Run, Summary
from agent_service.platform import PlatformClient, PlatformUnavailable
from agent_service.worker import Worker
from contracts.agent_platform_v1 import MAX_REVIEW_IMAGE_BYTES
from contracts.agent_run_v1 import AgentRunRequest
from contracts.production_v1 import validated


MANAGE = "/internal/v1/manage"
RUNS = "/internal/v1/agent-runs"
SCHEMA = {"type": "object", "required": ["reply"], "properties": {"reply": {"type": "string"}}}


class Platform:
    def __init__(self):
        self.deadline = timezone.now() + timedelta(minutes=10)
        self.active = True
        self.unavailable = False
        self.received = []
        self.registration_unavailable = False

    def context(self, execution, scope, **kwargs):
        if self.unavailable:
            raise PlatformUnavailable
        return {"active": self.active, "deadlineAt": self.deadline, "fixedInput": {"idea": "fixed"}, "inputRefs": []}

    def register(self, attempt):
        if self.registration_unavailable:
            raise PlatformUnavailable
        self.received.append((attempt.key, attempt.job_id))
        return ""


@pytest.fixture
def harness(settings, monkeypatch, transactional_db):
    platform = Platform()
    monkeypatch.setattr(PlatformClient, "context", platform.context)
    monkeypatch.setattr(PlatformClient, "register", platform.register)
    settings.AGENT_MANAGEMENT_TOKEN = "management"
    settings.AGENT_RUN_TOKEN = "runs"
    settings.AGENT_VERIFIER_TOKEN = "verifier"
    settings.AGENT_PLATFORM_TOKEN = "platform"
    settings.AGENT_MODEL_REGISTRY = {"fixed": {
        "name": "Fixed", "adapter": "fixed", "pool": "shared", "provider": "fixed",
        "parallelism": 2, "response": {"reply": "Fixed reply"},
    }}
    settings.AGENT_ROLE_REGISTRY = {"screenwriter": {"1": SCHEMA}}
    return platform, APIClient(HTTP_AUTHORIZATION="Bearer management"), APIClient(HTTP_AUTHORIZATION="Bearer runs")


def create_agent(client, skills=()):
    response = client.post(f"{MANAGE}/agents", {
        "name": "Writer", "modelId": "fixed", "prompt": "original", "skillIds": skills,
    }, format="json")
    assert response.status_code == 201, response.json()
    data = response.json()
    assert data["status"] == "stopped"
    assert client.post(f"{MANAGE}/agents/{data['id']}/start").json()["status"] == "started"
    return data["id"]


def request(agent_id, platform, **kwargs):
    return {
        "schemaVersion": "1", "executionId": str(uuid4()), "taskId": str(uuid4()), "projectId": str(uuid4()),
        "deadlineAt": platform.deadline.isoformat(), "agentId": agent_id,
        "role": "screenwriter", "stepKey": "write", "prompt": "Write a short scene.", **kwargs,
    }


def post_run(client, body):
    response = client.post(RUNS, body, format="json")
    assert response.status_code == 202, response.json()
    return response.json()


def scope(body):
    return {key: body[key] for key in ("schemaVersion", "projectId", "taskId")}


@pytest.mark.parametrize("role, version", [("image_reviewer", "1"), ("image_producer", image_producer.CHECK_VERSION)])
def test_image_agents_read_the_authorized_upload_and_pass_actual_bytes(harness, settings, monkeypatch, role, version):
    platform, manage, runner = harness
    settings.AGENT_ROLE_REGISTRY[role] = {version: SCHEMA}
    agent = create_agent(manage)
    body = request(agent, platform, role=role, stepVersion=version)
    assert runner.post(RUNS, body, format="json").status_code == 400

    settings.AGENT_MODEL_REGISTRY["fixed"]["capabilities"] = ["text", "image"]
    candidate = str(uuid4())
    monkeypatch.setattr(PlatformClient, "context", lambda self, *args, **kwargs: {
        **platform.context(*args, **kwargs),
        "fixedInput": {"candidateUploadId": candidate, "imageProductionAgentId": agent},
    })
    if role == "image_producer":
        rejected = runner.post(RUNS, {**body, "agentId": create_agent(manage)}, format="json")
        assert rejected.status_code == 400
    raw = b"image-file-payload"
    read_url = "http://object-storage:9000/private/test.png"

    def platform_request(self, method, execution_id, resource, payload, **options):
        assert (method, str(execution_id), resource) == ("POST", body["executionId"], "agent-input-reads")
        assert payload == {**scope(body), "executionId": body["executionId"], "uploadId": candidate}
        return httpx.Response(200, json={"uploadId": candidate, "method": "GET", "url": read_url,
                                        "contentType": "image/png", "sizeBytes": len(raw),
                                        "expiresAt": platform.deadline.isoformat()})

    monkeypatch.setattr(PlatformClient, "_request", platform_request)

    def exchange(method, url, *, deadline, max_bytes):
        assert method == "GET" and url == read_url and max_bytes == len(raw)
        return httpx.Response(200, content=raw)

    monkeypatch.setattr("agent_service.platform.exchange", exchange)

    class Inspector(FixedAdapter):
        def submit(self, key, phase, payload, deadline):
            [image] = payload["inputImages"]
            assert image["uploadId"] == candidate and image["contentType"] == "image/png"
            assert b64decode(image["base64"]) == raw
            return super().submit(key, phase, payload, deadline)

    run = post_run(runner, body)
    assert Worker(adapters=Inspector).tick()
    saved = Run.objects.get(pk=run["id"])
    assert saved.status == "succeeded"
    assert "base64" not in str(saved.snapshot) and read_url not in str(saved.snapshot)
    if role == "image_producer":
        assert saved.snapshot["productionPromptVersion"] == image_producer.PROMPT_VERSION
        assert "生产协作规则" in saved.snapshot["systemPrompt"] and not saved.snapshot["skills"]


def test_image_reviewer_adds_full_size_views_within_the_byte_budget(harness, settings, monkeypatch):
    platform, manage, runner = harness
    settings.AGENT_ROLE_REGISTRY["image_reviewer"] = {"1": SCHEMA}
    settings.AGENT_MODEL_REGISTRY["fixed"]["capabilities"] = ["text", "image"]
    agent = create_agent(manage)
    body = request(agent, platform, role="image_reviewer")
    candidate, front, side = (str(uuid4()) for _ in range(3))
    views = [{"view": "front", "uploadId": front}, {"view": "side", "uploadId": side}]
    monkeypatch.setattr(PlatformClient, "context", lambda self, *args, **kwargs: {
        **platform.context(*args, **kwargs),
        "fixedInput": {"candidateUploadId": candidate, "imageReviewViewUploads": views},
    })
    sizes = {candidate: 10, front: 5, side: MAX_REVIEW_IMAGE_BYTES + 1}
    reads = []

    def platform_request(self, method, execution_id, resource, payload, **options):
        reads.append(payload["uploadId"])
        upload = payload["uploadId"]
        return httpx.Response(200, json={"uploadId": upload, "method": "GET", "url": f"http://objects:9000/{upload}",
                                        "contentType": "image/jpeg", "sizeBytes": sizes[upload],
                                        "expiresAt": platform.deadline.isoformat()})

    monkeypatch.setattr(PlatformClient, "_request", platform_request)
    monkeypatch.setattr("agent_service.platform.exchange", lambda method, url, *, deadline, max_bytes: httpx.Response(
        200, content=b"x" * max_bytes))

    class Inspector(FixedAdapter):
        def submit(self, key, phase, payload, deadline):
            assert [image["uploadId"] for image in payload["inputImages"]] == [candidate, front]
            return super().submit(key, phase, payload, deadline)

    run = post_run(runner, body)
    assert Worker(adapters=Inspector).tick()
    assert reads == [candidate, front, side]
    assert Run.objects.get(pk=run["id"]).status == "succeeded"


@pytest.mark.parametrize(("views", "returned_view", "status"), [
    (["overview", "all"], "overview", "succeeded"),
    (["overview", "all"], "all", "succeeded"),
    (["overview", "all"], "front", "failed"),
    (None, "front", "succeeded"),
])
def test_image_review_views_are_validated_against_the_current_candidate(
    views, returned_view, status, harness, settings, monkeypatch,
):
    platform, manage, runner = harness
    model = settings.AGENT_MODEL_REGISTRY["fixed"]
    model["capabilities"] = ["text", "image"]
    model["response"] = {"decision": "revise", "issues": [{"view": returned_view}]}
    schema = {"type": "object", "required": ["decision", "issues"], "properties": {
        "decision": {"const": "revise"},
        "issues": {"type": "array", "items": {"properties": {
            "view": {"enum": ["front", "overview", "all"]},
        }}},
    }}
    settings.AGENT_ROLE_REGISTRY["image_reviewer"] = {"1": schema}
    fixed = {"candidateUploadId": str(uuid4())}
    if views:
        fixed["imageReviewViews"] = views
    monkeypatch.setattr(PlatformClient, "context", lambda self, *args, **kwargs: {
        **platform.context(*args, **kwargs), "fixedInput": fixed,
    })
    monkeypatch.setattr(PlatformClient, "review_images", lambda self, run: [])
    run = post_run(runner, request(create_agent(manage), platform, role="image_reviewer"))
    assert Worker().tick()
    saved = Run.objects.get(pk=run["id"])
    assert saved.status == status
    assert "allOf" not in schema
    if status == "failed":
        assert saved.error["code"] == "invalid_model_output"
        assert saved.result is None
    else:
        assert saved.result["data"] == model["response"]


def test_management_snapshots_history_and_stopped_replay(harness):
    platform, manage, runner = harness
    skill = manage.post(f"{MANAGE}/skills", {"name": "Formatting", "content": "old"}, format="json").json()
    first_id = create_agent(manage, [skill["id"]])
    second_id = create_agent(manage, [skill["id"]])
    assert APIClient().get(f"{MANAGE}/agent-models").status_code == 401
    assert manage.get(f"{MANAGE}/agent-models").json() == {"items": [{"id": "fixed", "name": "Fixed"}]}
    skill_url = f"{MANAGE}/skills/{skill['id']}"
    assert len(manage.get(skill_url).json()["agents"]) == 2
    assert manage.delete(skill_url).json()["code"] == "skill_mounted"

    first_body = request(first_id, platform, sessionName="Project A")
    first = post_run(runner, first_body)
    agent_url = f"{MANAGE}/agents/{first_id}"
    assert manage.patch(agent_url, {"configVersion": 1, "prompt": "updated"}, format="json").status_code == 200
    assert manage.patch(agent_url, {"configVersion": 1, "prompt": "stale"}, format="json").json()["code"] == "stale_version"
    assert manage.patch(skill_url, {"version": 1, "content": "new"}, format="json").json()["version"] == 2

    second = post_run(runner, {**first_body, "stepKey": "revise"})
    cross_agent = post_run(runner, request(second_id, platform, sessionName="Project A"))
    assert first["sessionId"] == second["sessionId"] != cross_agent["sessionId"]
    snapshots = [Run.objects.get(pk=item["id"]).snapshot for item in (first, second, cross_agent)]
    assert [(item["systemPrompt"], item["skills"][0]["content"]) for item in snapshots] == [
        ("original", "old"), ("updated", "new"), ("original", "new"),
    ]

    manage.post(f"{agent_url}/stop")
    platform.unavailable = True
    replay = runner.post(RUNS, first_body, format="json")
    assert replay.status_code == 200 and replay.json()["id"] == first["id"]
    assert runner.post(RUNS, {**first_body, "prompt": "changed"}, format="json").status_code == 409
    assert manage.delete(agent_url).json()["code"] == "agent_busy"
    platform.unavailable = False
    assert runner.post(RUNS, {**first_body, "stepKey": "new"}, format="json").json()["code"] == "agent_stopped"
    assert runner.get(f"{RUNS}/{first['id']}", {**scope(first_body), "taskId": str(uuid4())}).status_code == 404
    assert manage.get(f"{agent_url}/sessions").json()["items"][0]["status"] == "processing"

    worker = Worker(platform)
    for _ in range(3):
        assert worker.tick()
    turn_url = f"{agent_url}/sessions/{first['sessionId']}/turns"
    latest = manage.get(turn_url, {"limit": 1}).json()
    assert [turn["turnNo"] for turn in latest["items"]] == [2]
    assert manage.get(turn_url, {"cursor": latest["nextCursor"]}).json()["items"][0]["id"] == first["turnId"]
    assert manage.get(turn_url, {"fromTurn": 1, "limit": 1}).json()["hasMoreAfter"]
    assert manage.get(turn_url, {"afterTurn": 1}).json()["items"][0]["reply"] == "Fixed reply"
    assert manage.get(f"{MANAGE}/agents/{second_id}/sessions/{first['sessionId']}/turns").status_code == 404
    assert manage.delete(agent_url).status_code == 204
    assert runner.post(RUNS, first_body, format="json").status_code == 410
    assert manage.patch(f"{MANAGE}/agents/{second_id}", {"configVersion": 1, "skillIds": []}, format="json").status_code == 200
    assert manage.delete(skill_url).status_code == 204


def test_real_pg_concurrent_admission_and_distinct_session_leases(harness):
    platform, manage, runner = harness
    agent_id = create_agent(manage)
    identical = request(agent_id, platform, sessionName="Named")
    body = validated(AgentRunRequest, identical)
    barrier = Barrier(2)

    def submit():
        try:
            barrier.wait(timeout=5)
            run, created = intake.accept(body, "workflow", platform)
            return run.pk, created
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(submit) for _ in range(2)]
        outcomes = [future.result(timeout=10) for future in futures]
    assert outcomes[0][0] == outcomes[1][0]
    assert sorted(created for _, created in outcomes) == [False, True]
    successor = post_run(runner, {**identical, "stepKey": "second"})
    different = post_run(runner, request(agent_id, platform))
    another = post_run(runner, request(agent_id, platform))
    assert Run.objects.get(pk=different["id"]).session.name != Run.objects.get(pk=another["id"]).session.name

    first_lease = queue.claim()
    second_lease = queue.claim()
    assert first_lease[0] == outcomes[0][0]
    assert str(second_lease[0]) in (different["id"], another["id"])
    assert queue.claim() is None
    Worker(platform).process(*first_lease)
    assert str(queue.claim()[0]) in (successor["id"], different["id"], another["id"])
    assert connection.vendor == "postgresql"


def test_restart_never_resubmits_unknown_and_late_jobs_are_registered(harness):
    platform, manage, runner = harness
    body = request(create_agent(manage), platform, sessionName="Named")
    created = post_run(runner, body)
    run_id, generation = queue.claim()
    attempt = queue.prepare_call(run_id, generation, body["executionId"], "answer", {})
    Run.objects.filter(pk=run_id).update(lease_until=timezone.now() - timedelta(seconds=1))
    retried = queue.claim()
    assert retried == (run_id, generation + 1)

    class Unknown:
        def lookup(self, key, *args):
            assert key == attempt.key
            return Evidence("unknown")

        def submit(self, *args):
            pytest.fail("recovery resubmitted an uncertain request")

    recovered = Worker(platform, adapters=lambda _: Unknown())
    recovered.process(*retried)
    assert runner.get(f"{RUNS}/{created['id']}", scope(body)).json()["status"] == "reconciling"
    verifier = APIClient(HTTP_AUTHORIZATION="Bearer verifier")
    evidence_url = f"/internal/v1/agent-executions/{body['executionId']}"
    assert runner.get(evidence_url, scope(body)).status_code == 401
    assert not verifier.post(evidence_url, {**scope(body), "executionId": body["executionId"]}, format="json").json()["requestsSettled"]
    assert runner.post(RUNS, {**body, "stepKey": "blocked"}, format="json").json()["code"] == "execution_inactive"
    Run.objects.filter(pk=run_id).update(next_action_at=timezone.now())
    assert queue.claim() is None

    platform.active = False
    queue.store_evidence(attempt.pk, Evidence("submitted", "late-job"), None)
    platform.registration_unavailable = True
    recovered.register_jobs()
    assert not Attempt.objects.get(pk=attempt.pk).registered
    platform.registration_unavailable = False
    recovered.register_jobs()
    assert platform.received == [(attempt.key, "late-job")]
    assert not verifier.get(evidence_url, scope(body)).json()["requestsSettled"]
    resolve_url = f"{evidence_url}/attempts/{attempt.key}/resolve"
    data = {**scope(body), "executionId": body["executionId"], "evidence": "job_inactive",
            "jobId": "late-job", "submissionClosed": True}
    assert verifier.post(resolve_url, {**data, "jobId": "wrong"}, format="json").status_code == 409
    assert verifier.post(resolve_url, data, format="json").status_code == 204
    assert verifier.get(evidence_url, scope(body)).json()["requestsSettled"]


def test_worker_losing_lease_after_intent_cannot_submit(harness, monkeypatch):
    platform, manage, runner = harness
    created = post_run(runner, request(create_agent(manage), platform))
    original = queue.prepare_call

    def pause_after_intent(*args, **kwargs):
        attempt = original(*args, **kwargs)
        Run.objects.filter(pk=created["id"]).update(lease_until=timezone.now() - timedelta(seconds=1))
        return attempt

    class NeverSubmit:
        def submit(self, *args):
            pytest.fail("The stale worker must never submit.")

    monkeypatch.setattr(queue, "prepare_call", pause_after_intent)
    worker = Worker(platform, adapters=lambda _: NeverSubmit())
    assert worker.tick()
    assert Attempt.objects.get(run_id=created["id"]).state == "rejected"


def test_verifier_requires_closed_submission_and_resolves_exact_late_conflict(harness):
    platform, manage, runner = harness
    body = request(create_agent(manage), platform)
    post_run(runner, body)
    run_id, generation = queue.claim()
    attempt = queue.prepare_call(run_id, generation, body["executionId"], "answer", {})
    Run.objects.filter(pk=run_id).update(lease_until=timezone.now() - timedelta(seconds=1))
    verifier = APIClient(HTTP_AUTHORIZATION="Bearer verifier")
    path = f"/internal/v1/agent-executions/{body['executionId']}"
    resolution_path = f"{path}/attempts/{attempt.key}/resolve"
    identity = {**scope(body), "executionId": body["executionId"]}
    assert verifier.post(path, identity, format="json").status_code == 200
    no_job = {**identity, "evidence": "no_job", "submissionClosed": False}
    assert verifier.post(resolution_path, no_job, format="json").status_code == 400
    assert verifier.post(resolution_path, {**no_job, "submissionClosed": True}, format="json").status_code == 204
    assert verifier.get(path, scope(body)).json()["requestsSettled"]

    queue.store_evidence(attempt.pk, Evidence("submitted", "late-job"), None)
    Worker(platform).register_jobs()
    queue.store_evidence(attempt.pk, Evidence("completed", "late-job"), {"reply": "late"})
    assert Run.objects.get(pk=run_id).status == "reconciling"
    assert not verifier.get(path, scope(body)).json()["requestsSettled"]
    queue.store_evidence(attempt.pk, Evidence("submitted", "different-late-job"), None)
    resolution = {**identity, "submissionClosed": True, "evidence": "registration_conflict"}
    response = verifier.post(resolution_path, {**resolution, "jobIds": ["late-job"]}, format="json")
    assert response.status_code == 409
    response = verifier.post(
        resolution_path, {**resolution, "jobIds": ["late-job", "different-late-job"]}, format="json",
    )
    assert response.status_code == 204
    settled = verifier.get(path, scope(body)).json()
    assert settled["requestsSettled"]
    assert settled["attempts"][0]["conflictingJobIds"] == ["different-late-job"]


def test_reopened_predecessor_delays_successor_without_wasting_its_intent(harness, monkeypatch):
    platform, manage, runner = harness
    agent_id = create_agent(manage)
    first_body = request(agent_id, platform, sessionName="Long running")
    first = post_run(runner, first_body)
    successor = post_run(runner, request(agent_id, platform, sessionName="Long running"))
    first_id, generation = queue.claim()
    attempt = queue.prepare_call(first_id, generation, first_body["executionId"], "answer", {})
    Run.objects.filter(pk=first_id).update(lease_until=timezone.now() - timedelta(seconds=1))
    verifier = APIClient(HTTP_AUTHORIZATION="Bearer verifier")
    freeze = f"/internal/v1/agent-executions/{first_body['executionId']}"
    identity = {**scope(first_body), "executionId": first_body["executionId"]}
    resolve = f"{freeze}/attempts/{attempt.key}/resolve"
    assert verifier.post(freeze, identity, format="json").status_code == 200
    assert verifier.post(resolve, {**identity, "submissionClosed": True, "evidence": "no_job"},
                         format="json").status_code == 204

    successor_lease = queue.claim()
    assert str(successor_lease[0]) == successor["id"]
    real_authorization = queue.call_authorization

    def reopen_before_send(*args):
        queue.store_evidence(attempt.pk, Evidence("submitted", "late"), None)
        return real_authorization(*args)

    class NeverSubmit:
        def submit(self, *args):
            pytest.fail("A successor cannot submit while its predecessor is unresolved.")

    with monkeypatch.context() as patch:
        patch.setattr(queue, "call_authorization", reopen_before_send)
        Worker(platform, adapters=lambda _: NeverSubmit()).process(*successor_lease)
    assert not Attempt.objects.filter(run_id=successor["id"]).exists()
    assert Run.objects.get(pk=successor["id"]).status == "queued"
    assert Run.objects.get(pk=first["id"]).status == "reconciling"
    worker = Worker(platform)
    worker.register_jobs()
    assert verifier.post(resolve, {**identity, "submissionClosed": True, "evidence": "job_inactive", "jobId": "late"},
                         format="json").status_code == 204
    Run.objects.filter(pk=successor["id"]).update(next_action_at=timezone.now())
    assert worker.tick()
    assert Run.objects.get(pk=successor["id"]).status == "succeeded"


def test_platform_outage_inactive_execution_and_late_completion(harness):
    platform, manage, runner = harness
    agent_id = create_agent(manage)
    body = request(agent_id, platform)
    created = post_run(runner, body)
    platform.unavailable = True
    worker = Worker(platform)
    assert worker.tick()
    assert not Attempt.objects.filter(run_id=created["id"]).exists()
    Run.objects.filter(pk=created["id"]).update(next_action_at=timezone.now())
    platform.unavailable = False
    platform.active = False
    assert worker.tick()
    assert Run.objects.get(pk=created["id"]).status == "expired"
    assert runner.post(RUNS, {**body, "stepKey": "new"}, format="json").status_code == 409

    platform.active = True
    accepted = post_run(runner, request(agent_id, platform))
    run_id, generation = queue.claim()
    run = Run.objects.get(pk=run_id)
    attempt = queue.prepare_call(run.pk, generation, run.receipt.execution_id, "answer", {})
    past = timezone.now() - timedelta(seconds=1)
    Run.objects.filter(pk=run.pk).update(lease_until=past, deadline=past)
    recovered = queue.claim()
    assert recovered == (run.pk, generation + 1)
    platform.active = False
    queue.store_evidence(attempt.pk, Evidence("completed", "late", {"reply": "late reply"}), {"reply": "late reply"})
    worker.process(run.pk, generation)
    assert Run.objects.get(pk=run.pk).status == "running"
    worker.process(*recovered)
    assert Run.objects.get(pk=accepted["id"]).status == "reconciling"
    worker.register_jobs()
    Run.objects.filter(pk=run.pk).update(next_action_at=timezone.now())
    worker.process(*queue.claim())
    assert Run.objects.get(pk=accepted["id"]).reply == "late reply"


def test_production_writer_uses_published_prompts_and_the_preserved_draft(harness, settings):
    platform, manage, runner = harness
    versions = settings.AGENT_ROLE_REGISTRY["screenwriter"]
    versions.update({"episode-script-draft-v2": SCHEMA, "episode-script-revision-v2": SCHEMA,
                     "series-plan-draft-v1": SCHEMA})
    skill = manage.post(f"{MANAGE}/skills", {"name": "Formatting", "content": "Mounted rule"}, format="json").json()
    agent_id = create_agent(manage, [skill["id"]])
    seen = []

    class Spy(FixedAdapter):
        def submit(self, key, phase, payload, timeout):
            seen.append(payload)
            return super().submit(key, phase, payload, timeout)

    worker = Worker(platform, adapters=Spy)
    body = request(agent_id, platform, sessionName="Episode 1")
    draft = post_run(runner, {**body, "stepVersion": "episode-script-draft-v2"})
    assert worker.tick()
    revision = post_run(runner, {
        **body, "stepKey": "revise", "stepVersion": "episode-script-revision-v2",
        "prompt": '根据第 1 轮的原稿处理审核意见。\n{"draftTurn":1,"review":"补齐钥匙去向"}', "preserveTurns": [1],
    })
    assert revision["sessionId"] == draft["sessionId"]
    assert worker.tick()
    assert "nextEpisodeHandoff" in seen[0]["systemPrompt"]
    assert "定向改稿" in seen[1]["systemPrompt"]
    assert "Fixed reply" not in seen[1]["prompt"]
    assert seen[1]["history"][0]["reply"] == "Fixed reply"
    assert all(payload["skills"] == [] and "## 生产协作规则" in payload["systemPrompt"] for payload in seen)
    assert Attempt.objects.get(run_id=revision["id"], phase="answer").manifest["productionPromptVersion"] == "screenwriter-v1"
    planning = post_run(runner, request(agent_id, platform, stepVersion="series-plan-draft-v1"))
    planning_prompt = Run.objects.get(pk=planning["id"]).snapshot["systemPrompt"]
    assert "## 全剧规划" in planning_prompt
    assert "## 分集剧本" not in planning_prompt


def test_published_art_reuses_the_authorized_session_and_stores_its_rules(harness, settings, monkeypatch):
    platform, manage, runner = harness
    workflows = Path(__file__).resolve().parents[3] / "workflows/n8n/t08"
    monkeypatch.syspath_prepend(str(workflows))
    from generate import fixed_models, role_registry

    roles = role_registry()["art_director"]
    settings.AGENT_ROLE_REGISTRY["art_director"] = roles
    model = settings.AGENT_MODEL_REGISTRY["fixed"]
    model["response"] = {"views": [{"view": "side", "baseView": "front", "prompt": "侧面全身", "checks": []}]}
    skill = manage.post(f"{MANAGE}/skills", {"name": "Old rules", "content": "Mounted rule"}, format="json").json()
    agent = create_agent(manage, [skill["id"]])
    seen = []

    class Inspector(FixedAdapter):
        def submit(self, key, phase, payload, deadline):
            seen.append(payload)
            return super().submit(key, phase, payload, deadline)

    worker = Worker(adapters=Inspector)
    body = request(agent, platform, role="art_director", stepVersion="art-asset-prompt-v1", sessionName="art/task-A")
    initial = post_run(runner, body)
    assert worker.tick()
    revision = post_run(runner, {**body, "stepKey": "repair", "preserveTurns": [1], "prompt": "第 1 轮，保留正面。"})
    assert worker.tick()
    assert initial["sessionId"] == revision["sessionId"] and revision["turnNo"] == 2
    assert seen[1]["history"][0]["turnNo"] == 1
    assert "baseView" in seen[1]["history"][0]["reply"]
    saved = Run.objects.get(pk=revision["id"])
    assert saved.result["data"] == model["response"]
    assert saved.snapshot["skills"] == []
    assert "## 生产协作规则" in saved.snapshot["systemPrompt"] and "## 关键素材出图提示词" in saved.snapshot["systemPrompt"]
    assert saved.attempts.get(phase="answer").manifest["productionPromptVersion"] == "art-director-v1"

    models = fixed_models("approved")
    for suffix, step in (("artDirectorV2", "series-plan-art-v2"), ("artDirector", "series-plan-art-v1")):
        model["response"] = models[f"t08-{suffix}"]["response"]
        run = post_run(runner, request(agent, platform, role="art_director", stepVersion=step))
        assert worker.tick()
        planning = Run.objects.get(pk=run["id"])
        assert planning.status == "succeeded"
        if step == "series-plan-art-v2":
            assert "characterDesigns" in planning.snapshot["systemPrompt"]
            assert planning.snapshot["productionPromptVersion"] == "art-director-v1"
        else:
            assert planning.snapshot["systemPrompt"] == "original"
            assert planning.snapshot["skills"][0]["id"] == skill["id"]


@pytest.mark.parametrize("role, version", [
    ("art_director", "art-asset-prompt-v1"),
    ("storyboard_director", "shot-composition-v2"),
    ("storyboard_director", "shot-design-v1"),
])
def test_visual_agent_receives_bytes_only_for_fixed_reference_versions(harness, settings, monkeypatch, role, version):
    platform, manage, runner = harness
    settings.AGENT_ROLE_REGISTRY[role] = {version: SCHEMA}
    settings.AGENT_MODEL_REGISTRY["fixed"]["capabilities"] = ["text", "image"]
    agent = create_agent(manage)
    ref = {"assetKey": "mei-uniform", "kind": "character", "versionId": str(uuid4())}
    body = request(agent, platform, role=role, stepVersion=version, inputRefs=[ref])
    monkeypatch.setattr(PlatformClient, "context", lambda self, *args, **kwargs: {
        **platform.context(*args, **kwargs), "inputRefs": [ref],
    })
    image = {"versionId": ref["versionId"], "contentType": "image/png", "base64": "dGVzdA=="}

    def read(self, execution_id, read_scope, source, limit, deadline, **kwargs):
        assert str(execution_id) == body["executionId"] and read_scope == scope(body)
        assert source == {"versionId": ref["versionId"]} and 0 < limit <= MAX_REVIEW_IMAGE_BYTES
        return image, 4

    monkeypatch.setattr(PlatformClient, "_read_image", read)

    class Inspector(FixedAdapter):
        def submit(self, key, phase, payload, deadline):
            assert payload["inputImages"] == [image]
            return super().submit(key, phase, payload, deadline)

    foreign = {**ref, "versionId": str(uuid4())}
    assert runner.post(RUNS, {**body, "inputRefs": [foreign]}, format="json").status_code == 400
    run = post_run(runner, body)
    assert Worker(adapters=Inspector).tick()
    saved = Run.objects.get(pk=run["id"])
    assert saved.status == "succeeded" and "base64" not in str(saved.snapshot)


@pytest.mark.parametrize("continuation", [True, False])
def test_video_producer_reads_bound_frames_and_current_clip(harness, settings, monkeypatch, continuation):
    platform, manage, runner = harness
    versions = ("video-production-plan-v1", "video-production-check-v1")
    settings.AGENT_ROLE_REGISTRY["video_producer"] = dict.fromkeys(versions, SCHEMA)
    agent = create_agent(manage)
    frame, clip = str(uuid4()), str(uuid4())
    ref = {"versionId": frame, "assetKey": "first", "kind": "image"}
    fixed = {"videoProducer": agent, **({"handoffUploadId": frame} if continuation else {"firstFrame": ref})}
    refs = [] if continuation else [ref]
    monkeypatch.setattr(PlatformClient, "context", lambda self, *args, **kwargs: {
        **platform.context(*args, **kwargs), "inputRefs": refs, "fixedInput": dict(fixed),
    })
    body = request(agent, platform, role="video_producer", stepVersion=versions[0], sessionName="shot", inputRefs=refs)
    assert runner.post(RUNS, body, format="json").status_code == 400
    settings.AGENT_MODEL_REGISTRY["fixed"]["capabilities"] = ["text", "image", "video"]

    def read(self, execution, read_scope, source, limit, deadline, **kwargs):
        return {**source, "contentType": "video/mp4" if kwargs.get("video") else "image/png"}, 4

    monkeypatch.setattr(PlatformClient, "_read_image", read)
    calls = []

    class Inspector(FixedAdapter):
        def submit(self, key, phase, payload, deadline):
            calls.append(payload)
            return super().submit(key, phase, payload, deadline)

    initial = post_run(runner, body)
    assert Worker(adapters=Inspector).tick()
    fixed["videoReviewUploadId"] = clip
    checked = post_run(runner, {**body, "stepKey": "review", "stepVersion": versions[1]})
    assert Worker(adapters=Inspector).tick()
    assert initial["sessionId"] == checked["sessionId"]
    assert "inputVideo" not in calls[0]
    assert calls[1]["inputVideo"] == {"uploadId": clip, "contentType": "video/mp4"}
    assert calls[1]["inputImages"][0]["uploadId" if continuation else "versionId"] == frame
    saved = Run.objects.get(pk=checked["id"])
    assert saved.snapshot["productionPromptVersion"] == "video-producer-v1" and not saved.snapshot["skills"]


def test_director_uses_published_rules_for_current_contracts(harness, settings):
    platform, manage, runner = harness
    versions = ("episode-breakdown-v2", "episode-breakdown-v3", "episode-breakdown-v4")
    settings.AGENT_ROLE_REGISTRY = {
        **settings.AGENT_ROLE_REGISTRY, "director": dict.fromkeys(versions, SCHEMA),
    }
    skill = manage.post(f"{MANAGE}/skills", {"name": "Old production rule", "content": "Old rule"}, format="json").json()
    agent_id = create_agent(manage, [skill["id"]])
    worker = Worker(platform)
    for version in versions:
        accepted = post_run(runner, request(agent_id, platform, role="director", stepVersion=version))
        assert worker.tick()
        run = Run.objects.get(pk=accepted["id"])
        assert run.status == "succeeded"
        assert run.snapshot["skills"] == []
        prompt = run.snapshot["systemPrompt"]
        assert "## 生产协作规则" in prompt and "逐句保留台词" in prompt and "maxShotDurationMs" in prompt
        assert ("characterId" in prompt) == (version != "episode-breakdown-v2")
        assert ("sourceParagraphs" in prompt) == version.endswith("-v4")
        assert run.attempts.get(phase="answer").manifest["productionPromptVersion"] == "director-v1"


@pytest.mark.parametrize(("role", "version", "prompt_version"), [
    ("director", "episode-breakdown-v3", "director-v1"),
    ("storyboard_director", "shot-design-v1", "storyboard-director-v1"),
])
def test_shot_retry_compacts_an_oversized_previous_draft(harness, settings, role, version, prompt_version):
    platform, manage, runner = harness
    settings.AGENT_ROLE_REGISTRY = {
        **settings.AGENT_ROLE_REGISTRY, role: {version: SCHEMA},
    }
    previous_draft = "previous shot " * 300
    settings.AGENT_MODEL_REGISTRY["fixed"].update(
        contextLimit=5400, outputLimit=200, response={"reply": previous_draft},
    )
    agent_id = create_agent(manage)
    body = request(agent_id, platform, role=role, stepVersion=version,
                   sessionName="Episode 1 shot 1", stepKey="shot-design.0")
    worker = Worker(platform)
    first = post_run(runner, body)
    assert worker.tick()
    original = Run.objects.get(pk=first["id"])
    assert original.reply == previous_draft
    assert original.snapshot["productionPromptVersion"] == prompt_version
    replay = runner.post(RUNS, body, format="json")
    assert replay.status_code == 200 and replay.json()["id"] == first["id"]

    retry = post_run(runner, {**body, "executionId": str(uuid4())})
    assert worker.tick()
    run = Run.objects.get(pk=retry["id"])
    assert retry["sessionId"] == first["sessionId"]
    assert run.status == "succeeded"
    assert run.attempts.get(phase="answer").manifest["summarySourceTurns"] == [1]
    original.refresh_from_db()
    assert original.reply == previous_draft

    pinned = post_run(runner, {**body, "executionId": str(uuid4()), "preserveTurns": [1]})
    assert worker.tick()
    pinned_run = Run.objects.get(pk=pinned["id"])
    assert pinned_run.status == "failed" and pinned_run.error["code"] == "context_limit"


def test_production_script_review_uses_read_only_contract(harness, settings):
    platform, manage, runner = harness
    contract_path = Path(__file__).resolve().parents[3] / "contracts/script-review-v2.schema.json"
    review_contract = json.loads(contract_path.read_text(encoding="utf-8"))
    settings.AGENT_ROLE_REGISTRY = {
        **settings.AGENT_ROLE_REGISTRY, "script_reviewer": {"episode-script-review-v3": review_contract},
    }
    issue = {
        "location": "Episode 1, scene 2", "description": "Mei identifies someone she has not seen",
        "severity": "major", "evidence": "Mei: I saw your mother.",
        "impact": "The reveal contradicts the earlier scene", "suggestion": "Use what Mei actually saw",
        "acceptance": "Mei does not know the person's identity", "afterExample": "Mei: Someone boarded.",
    }
    review = {"decision": "REVISE", "suggestions": [], "requiredChanges": [issue]}
    settings.AGENT_MODEL_REGISTRY["fixed"]["response"] = review
    skill = manage.post(f"{MANAGE}/skills", {"name": "Old rules", "content": "Mounted rule"}, format="json").json()
    agent_id = create_agent(manage, [skill["id"]])
    body = {**request(agent_id, platform, sessionName="Episode 1 review"), "role": "script_reviewer",
            "stepVersion": "episode-script-review-v3"}
    accepted = post_run(runner, body)
    worker = Worker(platform)
    assert worker.tick()
    saved = Run.objects.get(pk=accepted["id"])
    assert saved.result["data"] == review
    assert saved.snapshot["skills"] == []
    assert "## 分集剧本审核" in saved.snapshot["systemPrompt"]
    assert "## 生产协作规则" in saved.snapshot["systemPrompt"]
    assert saved.attempts.get(phase="answer").manifest["productionPromptVersion"] == "script-reviewer-v1"

    validator = Draft202012Validator(review_contract)
    assert validator.is_valid(review)
    assert validator.is_valid({**review, "decision": "REJECT", "requiredChanges": [{**issue, "severity": "critical"}]})
    assert validator.is_valid({"decision": "PASS", "suggestions": [{**issue, "severity": "minor"}], "requiredChanges": []})
    assert not validator.is_valid({**review, "draft": {"script": "Overwritten"}})
    assert not validator.is_valid({**review, "requiredChanges": [{k: v for k, v in issue.items() if k != "afterExample"}]})


def test_summary_records_sources_and_preserves_original_history(harness, settings):
    platform, manage, runner = harness
    settings.AGENT_MODEL_REGISTRY["fixed"].update(contextLimit=2450, outputLimit=200)
    agent_id = create_agent(manage)
    body = request(agent_id, platform, sessionName="Long session")
    seen = []

    class Spy(FixedAdapter):
        def submit(self, key, phase, payload, timeout):
            seen.append((phase, payload))
            return super().submit(key, phase, payload, timeout)

    worker = Worker(platform, adapters=Spy)
    for index in range(6):
        post_run(runner, {**body, "stepKey": f"round-{index}", "prompt": f"source {index} " + ("exposition " * 38)})
        assert worker.tick()
    last = post_run(runner, {**body, "stepKey": "last", "preserveTurns": [1]})
    assert worker.tick()
    assert Summary.objects.filter(session_id=last["sessionId"]).exists()
    assert any(phase == "summary" for phase, _ in seen)
    phase, payload = seen[-1]
    assert phase == "answer"
    assert any(turn["turnNo"] == 1 and turn["prompt"].startswith("source 0 ") for turn in payload["history"])
    stored = manage.get(f"{MANAGE}/agents/{agent_id}/sessions/{last['sessionId']}/turns").json()
    assert len(stored["items"]) == 7
    assert all(turn["status"] == "succeeded" for turn in stored["items"])


def test_agent_runtime_openapi_is_current():
    current = Path(__file__).resolve().parents[3] / "contracts/agent-runtime.yaml"
    schema = SchemaGenerator(urlconf="agent_service.run_urls").get_schema(public=True)
    assert current.read_bytes().replace(b"\r\n", b"\n") == OpenApiYamlRenderer().render(schema)
