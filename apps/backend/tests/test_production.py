from uuid import uuid4, uuid5

import httpx
import pytest
from django.core.exceptions import ImproperlyConfigured
from django.utils import timezone
from rest_framework.test import APIClient

from contracts import production_v1 as v1
from production.models import Project
from production.services import create_project
from scheduler.models import Dispatch, DispatchKind, Execution, Schedule, Task, TaskState
from scheduler.service import StateConflict
from scheduler.worker import Worker, configured_scheduler
from studio.agent_workflows import advance_workflow
from professional_sample import IDEA, VISUAL, prepare_sample


pytestmark = pytest.mark.django_db(transaction=True)
SCENE = VISUAL["assets"][0]
LINE = {"lineId": "line-1", "speaker": "Mei", "delivery": "lip_sync", "text": "Wait!"}
VOICEOVER = {"lineId": "line-2", "speaker": "Mei", "delivery": "voiceover", "text": "Nobody heard."}
CUE = {"cueId": "cue-1", "description": "Train brakes"}


def fake_outputs(execution, output):
    if not output.get("outputs"):
        return None
    return lambda locked, result: {
        item["slot"]: {"assetKey": item["assetKey"], "kind": item["kind"],
                       "versionId": str(uuid5(locked.pk, item["slot"]))}
        for item in output.get("outputs", [])
    }


class Pipeline:
    def __init__(self):
        self.scheduler = configured_scheduler()

    @staticmethod
    def advance(request, inputs, checkpoint):
        if request.task_type == "episode_script":
            return advance_workflow(request, inputs, checkpoint)
        dispatch = Dispatch.objects.get(execution_id=request.execution_id, kind=DispatchKind.MANAGED)
        result = prepare_sample(dispatch)
        if request.task_type == "episode_breakdown":
            for shot in result.output["data"]["shots"]:
                shot.update(sourceParagraphs=[1], dialogue=[])
        return result

    def drive_managed_until(self, until):
        for _ in range(300):
            if until():
                return
            Dispatch.objects.filter(kind=DispatchKind.MANAGED, delivered_at__isnull=True).update(
                available_at=timezone.now(),
            )
            Worker(self.scheduler, advance_workflow=self.advance, managed_prepare_outputs=fake_outputs).tick()
        pytest.fail("Production did not reach the expected state")


class EpisodeScriptRuntime:
    first_draft = {"script": "Mei leaves her pass at the station.", "nextEpisodeHandoff": "The attendant holds the pass."}
    revised = {"script": "Mei boards with her pass.", "nextEpisodeHandoff": "Mei holds the pass. The attendant did not see her leave."}
    next_draft = {"script": "Mei examines her pass on the train.", "nextEpisodeHandoff": ""}
    issue = {"location": "Station", "evidence": "Mei leaves the pass.", "impact": "The next scene needs it.",
             "description": "The pass is left behind.", "severity": "major", "suggestion": "Keep the pass.",
             "acceptance": "Have Mei keep the pass.", "afterExample": "Mei pockets her pass."}
    changes = {"decision": "REVISE", "suggestions": [], "requiredChanges": [issue]}

    def __init__(self, settings, monkeypatch, bindings, *, reject_revision=False):
        self.bindings = bindings
        settings.AGENT_SERVICE_URL = "http://agents:8010"
        settings.AGENT_RUN_TOKEN = "test-episode-agent-runtime"
        settings.AGENT_PLATFORM_TOKEN = "test-episode-agent-platform"
        self.platform = APIClient(HTTP_AUTHORIZATION="Bearer test-episode-agent-platform")
        self.reject_revision = reject_revision
        self.receipts = {}
        self.runs = {}
        self.replayed = []
        monkeypatch.setattr(httpx, "request", self.request)

    def request(self, method, url, *, params, json, headers, **kwargs):
        assert headers["Authorization"] == "Bearer test-episode-agent-runtime"
        if method == "GET":
            assert params["schemaVersion"] == v1.VERSION
            return httpx.Response(200, json=self.runs[url.rsplit("/", 1)[-1]])
        scope = {name: json[name] for name in ("projectId", "taskId", "schemaVersion")}
        assert scope["schemaVersion"] == v1.VERSION
        receipt = json["executionId"], json["stepKey"]
        if receipt in self.receipts:
            first_request, _, run = self.receipts[receipt]
            assert json == first_request
            self.replayed.append(receipt[1])
            return httpx.Response(200, json=run)

        context = self.platform.get(f"/internal/v1/executions/{receipt[0]}/agent-context", scope)
        assert context.status_code == 200 and context.json()["active"]
        fixed_input = context.json()["fixedInput"]
        assert "positions" not in fixed_input
        first_episode = fixed_input["episodeNumber"] == 1
        step = receipt[1].split(".")[1]
        assert receipt[1] == f"episode-script.{step}"
        assert json["agentId"] == self.bindings["screenwriter" if step in ("draft", "revise") else "script_reviewer"]
        result = {
            "draft": self.first_draft if first_episode else self.next_draft,
            "review": self.changes if first_episode else {
                "decision": "PASS", "suggestions": [{**self.issue, "severity": "minor"}], "requiredChanges": [],
            },
            "revise": {"action": "revise", "rationale": "Keep the pass.", "draft": self.revised} if first_episode
            else {"action": "retain", "rationale": "The pass is already present."},
            "recheck": self.changes if self.reject_revision else {"decision": "PASS", "suggestions": [], "requiredChanges": []},
        }[step]
        run = {
            "id": str(uuid4()), "agentId": json["agentId"], "sessionId": str(uuid4()), "turnId": str(uuid4()),
            "turnNo": 2 if step in ("revise", "recheck") else 1, "status": "succeeded", "deadlineAt": json["deadlineAt"],
            "error": None, "result": {"schemaVersion": json["stepVersion"], "data": result},
        }
        self.receipts[receipt] = json, fixed_input, run
        self.runs[run["id"]] = run
        if first_episode and step == "draft":
            raise httpx.ReadTimeout("Agent accepted the draft before losing the response")
        return httpx.Response(202, json=run)


def test_native_episode_script_hands_off_only_the_adopted_draft(settings, monkeypatch, production_positions):
    agent = EpisodeScriptRuntime(settings, monkeypatch, production_positions)
    project, root = create_project(IDEA)
    assert root.definition_version == "3" and root.input["positions"] == agent.bindings
    assert not Execution.objects.exists()
    pipeline = Pipeline()
    pipeline.scheduler.set_enabled(project.pk, True)
    pipeline.drive_managed_until(lambda: Task.objects.get(pk=root.pk).state == TaskState.COMPLETED)
    assert not Dispatch.objects.filter(kind=DispatchKind.WORKFLOW).exists()
    assert agent.replayed == ["episode-script.draft"]
    assert list(project.episodes.order_by("number").values_list("script", flat=True)) == [
        agent.revised["script"], agent.next_draft["script"],
    ]
    first, second = Task.objects.filter(schedule_id=project.pk, task_type="episode_script").order_by("input__episodeNumber")
    assert first.output == agent.revised and second.output == agent.next_draft
    records = list(agent.receipts.values())
    assert [request["stepVersion"] for request, _, _ in records] == [
        "episode-script-draft-v2", "episode-script-review-v3", "episode-script-revision-v2", "episode-script-review-v3",
        "episode-script-draft-v2", "episode-script-review-v3",
    ]
    assert records[2][0]["sessionName"] == records[0][0]["sessionName"]
    assert records[3][0]["sessionName"] == records[1][0]["sessionName"]
    assert records[2][0]["preserveTurns"] == records[3][0]["preserveTurns"] == [1]
    assert all("previousEpisodeHandoff" not in inputs for _, inputs, _ in records[:4])
    assert all(inputs["previousEpisodeHandoff"] == agent.revised["nextEpisodeHandoff"] for _, inputs, _ in records[4:])


def test_native_episode_script_recheck_blocks_downstream(settings, monkeypatch, production_positions):
    agent = EpisodeScriptRuntime(settings, monkeypatch, production_positions, reject_revision=True)
    project, _ = create_project(IDEA)
    pipeline = Pipeline()
    pipeline.scheduler.set_enabled(project.pk, True)
    pipeline.drive_managed_until(lambda: Task.objects.filter(task_type="episode_script", blocked_reason="script_review_limit").exists())
    assert len(agent.receipts) == 4
    assert not Task.objects.filter(task_type="episode_breakdown").exists()
    assert not project.episodes.get(number=1).script


def test_project_creation_replay_and_rollback(monkeypatch):
    project_id = uuid4()
    original = Project.objects.get_or_create

    def fail(*args, **kwargs):
        raise RuntimeError("write failed")

    with monkeypatch.context() as patch:
        patch.setattr(Project.objects, "get_or_create", fail)
        with pytest.raises(RuntimeError, match="write failed"):
            create_project(IDEA, project_id=project_id)
        assert not Schedule.objects.filter(pk=project_id).exists()
        assert not Task.objects.exists()

    project, root = create_project(f" {IDEA} ", project_id=project_id)
    assert original(schedule=project.schedule) == (project, False)
    assert (root.input["idea"], root.state, root.child_total) == (IDEA, TaskState.WAITING, 3)
    assert project.pk == project_id and not project.schedule.enabled
    assert create_project(IDEA, project_id=str(project_id)) == (project, root)
    with pytest.raises(StateConflict):
        create_project("Different", project_id=project_id)
    assert Project.objects.count() == Task.objects.count() == 1


def test_replay_freezes_positions_and_rejects_old_definition(monkeypatch, settings, production_positions):
    settings.IMAGE_FRAME_SIZE = {"width": 720, "height": 1280}
    settings.VIDEO_SELF_CHECK = False
    project, root = create_project(IDEA)
    settings.IMAGE_FRAME_SIZE = None
    settings.VIDEO_SELF_CHECK = True
    monkeypatch.setattr("production.services.production_agents", lambda: pytest.fail("Must not rebind"))
    _, replayed = create_project(IDEA, project_id=project.pk)
    assert replayed.input["positions"] == production_positions
    assert replayed.input["frameSize"] == {"width": 720, "height": 1280}
    assert replayed.input["videoSelfCheck"] is False
    Task.objects.filter(pk=root.pk).update(definition_version="2")
    with pytest.raises(StateConflict):
        create_project(IDEA, project_id=project.pk)


def test_invalid_frame_size_cannot_create_a_partial_project(settings):
    settings.IMAGE_FRAME_SIZE = {"width": 100, "height": 100}
    with pytest.raises(ImproperlyConfigured, match="STUDIO_IMAGE_FRAME_SIZE"):
        create_project(IDEA)
    assert not Schedule.objects.exists()


@pytest.mark.parametrize("fault", ["over-limit", "unknown-asset", "missing-transition", "missing-source"])
def test_invalid_director_breakdown_never_publishes_shots(fault):
    scheduler = configured_scheduler()
    project, _ = create_project(IDEA)
    scheduler.set_enabled(project.pk, True)

    def advance(request, inputs, checkpoint):
        dispatch = Dispatch.objects.get(execution_id=request.execution_id, kind=DispatchKind.MANAGED)
        result = prepare_sample(dispatch)
        if request.task_type == "episode_breakdown":
            shot = result.output["data"]["shots"][0]
            if fault == "over-limit":
                shot["estimatedDurationMs"] = inputs["maxShotDurationMs"] + 1
            elif fault == "unknown-asset":
                shot["assetKeys"] = ["never-declared"]
            else:
                del shot["transition" if fault == "missing-transition" else "sourceParagraphs"]
        return result

    worker = Worker(scheduler, advance_workflow=advance, managed_prepare_outputs=fake_outputs)
    while worker.tick():
        pass
    task = Task.objects.get(task_type="episode_breakdown")
    assert task.blocked_reason == "invalid_workflow_result"
    assert task.input["maxShotDurationMs"] == v1.DEFAULT_SHOT_DURATION_LIMIT_MS
    assert not project.episodes.get(number=1).shots.exists()
    assert not Task.objects.filter(task_type="shot_image").exists()
