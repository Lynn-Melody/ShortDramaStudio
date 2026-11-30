from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import pytest
from django.db import connection, connections
from django.utils import timezone
from drf_spectacular.generators import SchemaGenerator
from drf_spectacular.renderers import OpenApiYamlRenderer
from rest_framework.test import APIClient

from agent_service import intake, queue
from agent_service.adapters import Evidence, FixedAdapter
from agent_service.models import Attempt, Run, Summary
from agent_service.platform import PlatformClient, PlatformUnavailable
from agent_service.worker import Worker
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
    data = {**scope(body), "executionId": body["executionId"], "evidence": "job_inactive", "jobId": "late-job"}
    assert verifier.post(resolve_url, {**data, "jobId": "wrong"}, format="json").status_code == 409
    assert verifier.post(resolve_url, data, format="json").status_code == 204
    assert verifier.get(evidence_url, scope(body)).json()["requestsSettled"]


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
