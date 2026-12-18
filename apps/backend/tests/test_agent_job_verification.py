from copy import deepcopy
from datetime import timedelta
from io import StringIO
from uuid import uuid4

import httpx
import pytest
from django.core.management import call_command
from django.utils import timezone

from contracts.production_v1 import VERSION
from production.agent_job_verification import REPAIR_PHASES
from scheduler.models import Dispatch, Execution, Schedule, Task
from scheduler.service import PROVIDER_CHECK


pytestmark = pytest.mark.django_db


class Verification:
    def __init__(self, settings, monkeypatch):
        settings.AGENT_SERVICE_URL = "http://agent-fixture"
        monkeypatch.setenv("STUDIO_AGENT_VERIFIER_TOKEN", "fixture-secret")
        now = timezone.now()
        self.task = Task.objects.create(schedule=Schedule.objects.create(definition_version=VERSION),
                                        task_type="scene_asset", definition_version=VERSION, child_total=0,
                                        attempt_count=1, blocked_reason=PROVIDER_CHECK)
        self.run_id = str(uuid4())
        self.run = {
            "id": self.run_id, "agentId": str(uuid4()), "sessionId": str(uuid4()), "turnId": str(uuid4()),
            "turnNo": 1, "status": "failed", "result": None, "deadlineAt": now.isoformat(),
            "error": {"code": "invalid_model_output", "detail": "PRIVATE"},
        }
        self.attempts = []
        self.execution = Execution.objects.create(
            task=self.task, state="failed", snapshot={}, started_at=now - timedelta(seconds=10), ended_at=now,
            deadline_at=now + timedelta(minutes=2), workflow_accepted_at=now, provider_requests_reserved=True,
            result={"outcome": "failed", "error_code": "asset_prompt_writer_failed", "retryable": False},
        )
        self.add_attempt("answer")
        self.task.current_execution = self.execution
        self.task.save()
        Dispatch.objects.create(execution=self.execution, kind="local", available_at=now, delivered_at=now)
        self.dispatch = Dispatch.objects.create(
            execution=self.execution, kind="managed", available_at=now, delivered_at=now,
            payload={"name": "global_visual_asset", "checkpoint": {
                "imageProvider": "fixture", "promptWork": {"draftRunId": self.run_id},
            }},
        )
        self.methods = []
        self.frozen = False
        self.on_read = None
        monkeypatch.setattr(httpx, "request", self.request)

    def add_attempt(self, phase):
        key = str(uuid4())
        attempt = {
            "attemptId": key, "stepKey": f"agent:{key}", "jobId": f"job-{key}", "state": "completed",
            "phase": phase, "provider": "fixture", "runId": self.run_id, "registered": True,
            "registrationError": "", "conflictingJobIds": [], "liveLease": False,
        }
        self.attempts.append(attempt)
        self.execution.provider_jobs[attempt["stepKey"]] = {"provider": "fixture", "job_id": attempt["jobId"]}
        self.execution.save(update_fields=["provider_jobs"])

    def request(self, method, url, **kwargs):
        assert url == f"http://agent-fixture/internal/v1/agent-executions/{self.execution.pk}"
        assert kwargs["headers"] == {"Authorization": "Bearer fixture-secret"}
        assert not kwargs["trust_env"] and not kwargs["follow_redirects"]
        scope = {"projectId": str(self.task.schedule_id), "taskId": str(self.task.pk), "schemaVersion": VERSION}
        if method == "POST":
            assert kwargs["json"] == {**scope, "executionId": str(self.execution.pk)}
            self.frozen = True
        else:
            assert method == "GET" and kwargs["params"] == scope
        self.methods.append(method)
        response = {"attempts": deepcopy(self.attempts), "runs": [deepcopy(self.run)],
                    "frozen": self.frozen, "requestsSettled": self.frozen}
        if self.on_read:
            self.on_read(response)
        return httpx.Response(200, json=response)

    def command(self, *args):
        output = StringIO()
        call_command("verify_agent_jobs", *args, stdout=output)
        self.task.refresh_from_db()
        self.execution.refresh_from_db()
        assert "PRIVATE" not in output.getvalue() and "fixture-secret" not in output.getvalue()
        return output.getvalue()


@pytest.fixture
def fixture(settings, monkeypatch):
    return Verification(settings, monkeypatch)


def test_preview_scope_freeze_reread_and_idempotent_confirmation(fixture):
    assert not fixture.command("--project", str(uuid4()))
    assert not fixture.command("--execution", str(uuid4()))
    for phase in REPAIR_PHASES:
        fixture.add_attempt(phase)
    assert "eligible" in fixture.command("--project", str(fixture.task.schedule_id))
    assert fixture.methods == ["GET"] and fixture.execution.provider_jobs_checked_at is None
    assert "confirmed" in fixture.command("--apply", "--execution", str(fixture.execution.pk))
    assert fixture.methods == ["GET", "GET", "POST", "GET"]
    assert fixture.execution.provider_jobs_checked_at and fixture.task.blocked_reason == "asset_prompt_writer_failed"
    assert fixture.task.retry_at is None and fixture.task.attempt_count == 1
    assert not fixture.command("--apply")


@pytest.mark.parametrize("review", [False, True])
def test_pure_script_output_and_review(fixture, review):
    fixture.task.task_type = "episode_script"
    fixture.task.save()
    code = "script_review_rejected" if review else "agent_step_failed"
    fixture.execution.result["error_code"] = code
    fixture.execution.save()
    checkpoint = {"results": {}, "runId": fixture.run_id}
    if review:
        fixture.run.update(status="succeeded", result={"schemaVersion": "review-v3", "data": {"decision": "REJECT"}},
                           error=None)
        checkpoint = {"results": {"review": {"turnNo": 1, "data": {"decision": "REJECT"}}}}
    fixture.dispatch.payload = {"name": "episode_script", "checkpoint": checkpoint}
    fixture.dispatch.save()
    assert "confirmed" in fixture.command("--apply")
    assert fixture.task.blocked_reason == code and fixture.task.retry_at is None


@pytest.mark.parametrize(("key", "value"), [
    ("round", 1), ("views", {"front": "previous"}), ("approvedPrompts", {}),
    ("candidateUploadId", "candidate"), ("promptWork", {"attempt": 1, "draftRunId": "older"}),
])
def test_direct_image_stages_excluded_before_freeze(fixture, key, value):
    fixture.dispatch.payload["checkpoint"][key] = value
    fixture.dispatch.save()
    assert "ineligible" in fixture.command("--apply")
    assert not fixture.methods


@pytest.mark.parametrize(("field", "value"), [
    ("liveLease", True), ("liveLease", "false"), ("state", "submitted"), ("state", "unknown"),
    ("state", "resolved"), ("registered", False), ("registrationError", "failed"),
    ("conflictingJobIds", ["other"]), ("jobId", ""), ("jobId", "late"), ("provider", "different"),
    ("stepKey", "agent:other"), ("runId", str(uuid4())), ("phase", "summary"), ("phase", "unexpected"),
])
def test_incomplete_or_conflicting_agent_evidence(fixture, field, value):
    fixture.attempts[0][field] = value
    fixture.command("--apply")
    assert fixture.methods == ["GET"] and fixture.task.blocked_reason == PROVIDER_CHECK


@pytest.mark.parametrize("scenario", ["empty", "lost_run", "timeout", "retryable", "dispatch_lease",
                                      "missing_answer", "skipped_repair", "video", "extra_job", "duplicate_provider_id"])
def test_unproven_executions_remain_blocked(fixture, scenario):
    if scenario == "empty":
        fixture.attempts.clear()
    elif scenario == "lost_run":
        fixture.run["id"] = str(uuid4())
    elif scenario == "timeout":
        fixture.execution.state = "expired"
    elif scenario == "retryable":
        fixture.execution.result["retryable"] = True
    elif scenario == "dispatch_lease":
        fixture.dispatch.lease_id = uuid4()
        fixture.dispatch.lease_until = timezone.now() + timedelta(minutes=1)
    elif scenario == "missing_answer":
        fixture.attempts[0]["phase"] = "format_repair"
    elif scenario == "skipped_repair":
        fixture.add_attempt("format_repair_2")
    elif scenario == "duplicate_provider_id":
        fixture.add_attempt("format_repair")
        old, new = fixture.attempts
        new["jobId"] = old["jobId"]
        fixture.execution.provider_jobs[new["stepKey"]]["job_id"] = old["jobId"]
    elif scenario == "video":
        fixture.dispatch.payload["name"] = "native_shot_video"
    elif scenario == "extra_job":
        fixture.execution.provider_jobs["seedream"] = {"provider": "seedream", "job_id": "other"}
    fixture.execution.save()
    fixture.dispatch.save()
    fixture.command("--apply")
    assert "POST" not in fixture.methods and fixture.execution.provider_jobs_checked_at is None


@pytest.mark.parametrize("change", ["agent", "platform", "unsettled", "transport"])
def test_races_and_unavailable_evidence_preserve_block(fixture, change):
    def interfere(response):
        if change == "transport":
            raise httpx.ReadTimeout("PRIVATE")
        if change == "unsettled" and fixture.frozen:
            response["requestsSettled"] = False
        if len(fixture.methods) == 3:
            if change == "agent":
                response["attempts"][0]["liveLease"] = True
            elif change == "platform":
                fixture.execution.provider_jobs["agent:late"] = {"provider": "fixture", "job_id": "late"}
                fixture.execution.save(update_fields=["provider_jobs"])

    fixture.on_read = interfere
    fixture.command("--apply")
    assert fixture.task.blocked_reason == PROVIDER_CHECK and fixture.execution.provider_jobs_checked_at is None


def test_cached_success_without_an_attempt_preserves_block(fixture):
    fixture.task.task_type = "episode_script"
    fixture.task.save()
    fixture.execution.result["error_code"] = "agent_step_failed"
    fixture.execution.save()
    fixture.dispatch.payload = {"name": "episode_script", "checkpoint": {
        "runId": fixture.run_id, "results": {"draft": {"turnNo": 1, "data": {"script": "prior"}}},
    }}
    fixture.dispatch.save()

    def add_cached_run(response):
        response["runs"].append({
            **fixture.run, "id": str(uuid4()), "status": "succeeded", "error": None,
            "result": {"schemaVersion": "episode-script-draft-v2", "data": {"script": "prior"}},
        })

    fixture.on_read = add_cached_run
    assert "unsettled" in fixture.command("--apply")
    assert fixture.methods == ["GET"]
