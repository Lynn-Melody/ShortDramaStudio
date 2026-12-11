from datetime import timedelta
from decimal import Decimal
from uuid import uuid4, uuid5

import httpx
import pytest
from django.contrib.auth.models import Group
from django.db import connection
from django.utils import timezone
from rest_framework.test import APIClient

from contracts import production_v1 as v1
from media.models import AssetItem, AssetVersion, ExecutionUpload
from production.models import Episode, Project, Shot
from production.services import create_project
from scheduler.models import Dispatch, DispatchKind, Execution, ExecutionState, Schedule, Task, TaskState
from scheduler.service import PROVIDER_CHECK, StateConflict
from scheduler.tasks import Completed, Failed, PlanError
from scheduler.worker import Worker, configured_scheduler
from studio.agent_workflows import advance_workflow


pytestmark = pytest.mark.django_db(transaction=True)
IDEA = "A conductor follows the last train home."
SCENE = {"assetKey": "station", "kind": "scene", "title": "Station", "description": "An old station"}
PROP = {"assetKey": "pass", "kind": "prop", "title": "Pass", "description": "A worn ticket"}
SECOND_SCENE = {"assetKey": "street", "kind": "scene", "title": "Street", "description": "A dark street"}
CHARACTER = {"assetKey": "mei", "kind": "character", "title": "Mei", "description": "A conductor"}
LINE = {"lineId": "line-1", "speaker": "Mei", "delivery": "lip_sync", "text": "Wait!"}
VOICEOVER = {"lineId": "line-2", "speaker": "Mei", "delivery": "voiceover", "text": "Nobody heard."}
CUE = {"cueId": "cue-1", "description": "Train brakes"}


def descriptor(slot, key, kind):
    return {"slot": slot, "assetKey": key, "kind": kind, "title": key, "uploadId": str(uuid4())}


def fake_result(task_type, inp):
    data, outputs = {}, []
    episode = inp.get("episodeNumber", 0)
    shot = inp.get("shotNumber", 0)

    def shot_key(role, position=None):
        return v1.production_asset_key(episode, role, shot_number=shot, position=position)

    if task_type == "series_plan":
        data = {
            "title": "Night Service", "world": "A night train takes a secret route.",
            "visualGuide": "Cool fluorescent light", "characters": [{"name": "Mei", "profile": "Conductor"}],
            "episodes": [{"title": f"Episode {i}", "outline": "Mei boards the train"} for i in (1, 2)],
            "assets": [SCENE, SECOND_SCENE, CHARACTER],
        }
    elif task_type == "episode_script":
        data = {"script": "INT. STATION - NIGHT\nMei boards the train."}
    elif task_type == "episode_breakdown":
        data = {
            "assets": [PROP] if episode == 1 else [],
            "shots": [
                {"sceneId": scene, "description": "Mei climbs the stairs", "estimatedDurationMs": 900,
                 "assetKeys": ["pass", "mei"], "dialogue": [LINE, VOICEOVER] if i == 1 else [],
                 "sound": [] if episode == 2 and i == 2 else [CUE]}
                for i, scene in enumerate(["station", "station" if episode == 1 else "street"], 1)
            ],
        }
    elif task_type.endswith("_asset"):
        asset = inp["asset"]
        data = {"selectedSlot": "chosen"}
        outputs = [descriptor(slot, asset["assetKey"], asset["kind"]) for slot in ("candidate", "chosen")]
    elif task_type == "shot_image":
        data = {"selectedSlot": "chosen"}
        outputs = [descriptor(slot, shot_key("image"), "image") for slot in ("candidate", "chosen")]
    elif task_type == "shot_dialogue":
        data = {"takes": [
            {"lineId": "line-1", "slot": "line-1", "startMs": 100, "endMs": 2100, "durationMs": 2000},
            {"lineId": "line-2", "slot": "line-2", "startMs": 2200, "endMs": 3000, "durationMs": 800},
        ]}
        outputs = [
            descriptor(take["slot"], shot_key("dialogue", position), "audio")
            for position, take in enumerate(data["takes"], 1)
        ]
    elif task_type == "shot_video":
        data = {"selectedSlot": "main", "durationMs": inp["targetDurationMs"]}
        outputs = [descriptor("main", shot_key("video"), "video")]
        if continuation := inp.get("continuation"):
            data["handoff"] = {"frameMs": continuation["outMs"] - 1, "outMs": continuation["outMs"]}
            outputs.append(descriptor("handoff", shot_key("handoff"), "image"))
    elif task_type == "shot_sound":
        data = {"takes": [{"cueId": cue["cueId"], "slot": cue["cueId"]} for cue in inp["sound"]]}
        outputs = [
            descriptor(take["slot"], shot_key("sound", position), "audio")
            for position, take in enumerate(data["takes"], 1)
        ]
    elif task_type == "episode_edit":
        outputs = [
            descriptor(slot, v1.production_asset_key(episode, slot), kind)
            for slot, kind in v1.DELIVERY_KINDS.items()
        ]
    else:
        raise AssertionError(task_type)
    return Completed({"data": data, "outputs": outputs})


def version_id(execution_id, slot):
    return str(uuid5(execution_id, slot))


def fake_register(execution, output):
    # Group rows stand in for T04's rows to verify the real transaction boundary.
    assert connection.in_atomic_block
    refs = {}
    for item in output["outputs"]:
        slot = item["slot"]
        version = version_id(execution.id, slot)
        Group.objects.create(name=version)
        refs[slot] = {"assetKey": item["assetKey"], "kind": item["kind"], "versionId": version}
    return refs


class Pipeline:
    def __init__(self):
        self.scheduler = configured_scheduler()
        self.pending = {}
        self.calls = []
        self.worker = Worker(self.scheduler, dispatch_workflow=self.accept)

    def accept(self, request):
        acceptance = self.scheduler.accept_workflow(request.execution_id)
        assert acceptance.status == "accepted"
        assert request.name == v1.LEAVES[request.task_type][0]
        assert request.definition_version == v1.VERSION
        assert v1.validate_leaf_input(request.task_type, acceptance.payload) == acceptance.payload
        self.pending[request.execution_id] = (request, acceptance.payload)
        self.calls.append((request, acceptance.payload))

    def idle(self, *, blocked=()):
        for _ in range(150):
            if not self.worker.tick():
                break
        else:
            pytest.fail("Worker did not reach idle")
        assert list(Task.objects.exclude(blocked_reason="").values_list("task_type", "blocked_reason")) == list(blocked)

    def requests(self, task_type):
        return [(req, inp) for req, inp in self.pending.values() if req.task_type == task_type]

    def complete(self, request, inp, *, result=None):
        if result is None:
            result = fake_result(request.task_type, inp)
        recorder = fake_register if result.output["outputs"] else None
        assert self.scheduler.submit_workflow_result(request.execution_id, result, record_outputs=recorder) == "applied"
        count = Group.objects.count()
        assert self.scheduler.submit_workflow_result(request.execution_id, result, record_outputs=fake_register) == "already_processed"
        assert Group.objects.count() == count
        self.pending.pop(request.execution_id)

    def finish_type(self, task_type, count):
        requests = self.requests(task_type)
        assert len(requests) == count
        for req, inp in requests:
            self.complete(req, inp)
        self.idle()
        return requests

    def drive_managed_until(self, until):
        for _ in range(300):
            if until():
                return
            for request, inputs in list(self.pending.values()):
                self.complete(request, inputs)
            Dispatch.objects.filter(kind=DispatchKind.MANAGED, delivered_at__isnull=True).update(
                available_at=timezone.now(),
            )
            # A fresh Worker reads each step from the persisted dispatch checkpoint.
            Worker(self.scheduler, dispatch_workflow=self.accept, advance_workflow=advance_workflow).tick()
        pytest.fail("Production did not reach the expected state")


class EpisodeScriptRuntime:
    first_draft = {"script": "Mei leaves her pass at the station.", "nextEpisodeHandoff": "The attendant holds the pass."}
    revised = {"script": "Mei boards with her pass.", "nextEpisodeHandoff": "Mei holds the pass. The attendant did not see her leave."}
    next_draft = {"script": "Mei examines her pass on the train.", "nextEpisodeHandoff": ""}
    issue = {"location": "Station", "evidence": "Mei leaves the pass.", "impact": "The next scene needs it.",
             "description": "The pass is left behind.", "severity": "major", "suggestion": "Keep the pass.",
             "acceptance": "Have Mei keep the pass.", "afterExample": "Mei pockets her pass."}
    changes = {"decision": "REVISE", "suggestions": [], "requiredChanges": [issue]}

    def __init__(self, settings, monkeypatch, *, reject_revision=False):
        self.bindings = {role: str(uuid4()) for role in ("writer", "reviewer")}
        settings.EPISODE_SCRIPT_AGENTS = self.bindings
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
        assert "episodeScriptAgents" not in fixed_input
        first_episode = fixed_input["episodeNumber"] == 1
        step = receipt[1].split(".")[1]
        assert receipt[1] == f"episode-script.{step}"
        assert json["agentId"] == self.bindings["writer" if step in ("draft", "revise") else "reviewer"]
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


def test_native_episode_script_hands_off_only_the_adopted_draft(settings, monkeypatch):
    legacy, legacy_root = create_project(IDEA)
    agent = EpisodeScriptRuntime(settings, monkeypatch)
    project, root = create_project(IDEA)
    assert root.definition_version == legacy_root.definition_version == v1.VERSION
    assert root.input["episodeScriptAgents"] == agent.bindings
    settings.EPISODE_SCRIPT_AGENTS = {role: str(uuid4()) for role in agent.bindings}
    assert create_project(IDEA, project_id=legacy.pk)[1].input == legacy_root.input
    assert create_project(IDEA, project_id=project.pk)[1].input == root.input
    pipeline = Pipeline()
    pipeline.scheduler.set_enabled(project.pk, True)
    pipeline.drive_managed_until(lambda: Task.objects.get(pk=root.pk).state == TaskState.COMPLETED)
    assert "episode_script" not in [request.task_type for request, _ in pipeline.calls]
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

    pipeline.scheduler.set_enabled(legacy.pk, True)
    pipeline.drive_managed_until(lambda: bool(pipeline.requests("episode_script")))
    [(request, inputs)] = pipeline.requests("episode_script")
    assert request.schedule_id == legacy.pk and "previousEpisodeHandoff" not in inputs
    assert len(agent.receipts) == 6


def test_native_episode_script_recheck_blocks_downstream(settings, monkeypatch):
    agent = EpisodeScriptRuntime(settings, monkeypatch, reject_revision=True)
    project, _ = create_project(IDEA)
    pipeline = Pipeline()
    pipeline.scheduler.set_enabled(project.pk, True)
    pipeline.drive_managed_until(lambda: Task.objects.filter(task_type="episode_script", blocked_reason="script_review_limit").exists())
    assert len(agent.receipts) == 4
    assert not Task.objects.filter(task_type="episode_breakdown").exists()
    assert not project.episodes.get(number=1).script


@pytest.mark.parametrize("fault", [None, "over-limit", "unknown-asset", "first-continue", "missing-transition"])
def test_native_episode_breakdown_uses_fixed_director_and_duration_limit(settings, monkeypatch, fault):
    legacy, legacy_root = create_project(IDEA)
    director = str(uuid4())
    limit = 4000
    settings.EPISODE_BREAKDOWN_AGENTS = {"director": director}
    settings.EPISODE_MAX_SHOT_DURATION_MS = limit
    settings.AGENT_SERVICE_URL = "http://agents:8010"
    settings.AGENT_RUN_TOKEN = "test-breakdown-runtime"
    settings.AGENT_PLATFORM_TOKEN = "test-breakdown-platform"
    project, root = create_project(IDEA)
    assert root.input["episodeBreakdown"] == {
        "agents": {"director": director}, "maxShotDurationMs": limit, "sessionByEpisode": True,
    }
    settings.EPISODE_BREAKDOWN_AGENTS = {"director": str(uuid4())}
    settings.EPISODE_MAX_SHOT_DURATION_MS = 2000
    assert create_project(IDEA, project_id=project.pk)[1].input == root.input
    assert create_project(IDEA, project_id=legacy.pk)[1].input == legacy_root.input

    platform = APIClient(HTTP_AUTHORIZATION="Bearer test-breakdown-platform")
    posts = []
    run = None

    def agent_request(method, url, *, params, json, headers, **kwargs):
        nonlocal run
        assert headers["Authorization"] == "Bearer test-breakdown-runtime"
        if method == "GET":
            assert url.endswith(f'/agent-runs/{run["id"]}') and params["schemaVersion"] == v1.VERSION
            return httpx.Response(200, json=run)
        posts.append(json)
        if run is not None:
            assert json == posts[0]
            return httpx.Response(200, json=run)

        assert json["agentId"] == director and json["stepKey"] == "episode-breakdown.plan"
        assert json["role"] == "director" and json["stepVersion"] == "episode-breakdown-v2"
        assert json["schemaVersion"] == v1.VERSION
        assert json["sessionName"] == f"{project.pk}/director/{json['taskId']}"
        assert all(word in json["prompt"] for word in ("从什么画面开始", "主要可见动作", "结束状态", "maxShotDurationMs"))
        scope = {name: json[name] for name in ("projectId", "taskId", "schemaVersion")}
        context = platform.get(f'/internal/v1/executions/{json["executionId"]}/agent-context', scope)
        assert context.status_code == 200 and context.json()["active"]
        fixed = context.json()["fixedInput"]
        assert fixed == {
            "episodeNumber": 1, "script": project.episodes.get(number=1).script,
            "visualGuide": "Cool fluorescent light", "assets": [SCENE, SECOND_SCENE, CHARACTER],
            "maxShotDurationMs": limit,
        }
        data = fake_result("episode_breakdown", fixed).output["data"]
        first, second = data["shots"]
        first.update(transition="cut", estimatedDurationMs=limit)
        second.update(transition="continue")
        if fault == "over-limit":
            first["estimatedDurationMs"] = limit + 1
        elif fault == "unknown-asset":
            first["assetKeys"].append("unknown")
        elif fault == "first-continue":
            first["transition"] = "continue"
        elif fault == "missing-transition":
            del first["transition"]
        run = {
            "id": str(uuid4()), "agentId": director, "sessionId": str(uuid4()), "turnId": str(uuid4()),
            "turnNo": 1, "status": "succeeded", "deadlineAt": json["deadlineAt"], "error": None,
            "result": {"schemaVersion": "episode-breakdown-v2", "data": data},
        }
        raise httpx.ReadTimeout("Agent accepted the breakdown before losing the response")

    monkeypatch.setattr(httpx, "request", agent_request)
    pipeline = Pipeline()
    pipeline.scheduler.set_enabled(project.pk, True)
    tasks = Task.objects.filter(schedule_id=project.pk)
    pipeline.drive_managed_until(lambda: tasks.filter(task_type="episode_assets").exists()
                                 or tasks.filter(task_type="episode_breakdown", blocked_reason="invalid_workflow_result").exists())
    assert len(posts) == 2 and posts[0] == posts[1]
    assert not pipeline.requests("episode_breakdown")
    assert any(request.task_type == "episode_script" for request, _ in pipeline.calls)
    shots = Shot.objects.filter(episode__project=project).order_by("number")
    if fault is not None:
        assert not shots.exists() and not tasks.filter(task_type="episode_assets").exists()
        assert tasks.get(task_type="episode_breakdown").blocked_reason == "invalid_workflow_result"
        return
    assert [(shot.spec["transition"], shot.spec["estimatedDurationMs"]) for shot in shots] == [
        ("cut", limit), ("continue", 900),
    ]
    pipeline.scheduler.set_enabled(project.pk, False)
    pipeline.scheduler.set_enabled(legacy.pk, True)
    pipeline.drive_managed_until(lambda: bool(pipeline.requests("episode_breakdown")))
    [(request, inputs)] = pipeline.requests("episode_breakdown")
    assert request.schedule_id == legacy.pk and "maxShotDurationMs" not in inputs
    result = fake_result("episode_breakdown", inputs)
    result.output["data"]["shots"][0]["estimatedDurationMs"] = v1.DEFAULT_SHOT_DURATION_LIMIT_MS + 1
    pipeline.complete(request, inputs, result=result)
    assert Shot.objects.get(episode__project=legacy, number=1).spec["estimatedDurationMs"] > v1.DEFAULT_SHOT_DURATION_LIMIT_MS
    assert len(posts) == 2


def test_director_hands_two_episodes_to_art_and_storyboards(settings, monkeypatch):
    director = str(uuid4())
    settings.EPISODE_BREAKDOWN_AGENTS = {"director": director}
    settings.EPISODE_MAX_SHOT_DURATION_MS = 4000
    settings.AGENT_SERVICE_URL = "http://agents:8010"
    settings.AGENT_RUN_TOKEN = "test-director-runtime"
    settings.AGENT_PLATFORM_TOKEN = "test-director-platform"
    project, root = create_project(IDEA)
    design = {
        "characterId": "mei", "name": "Mei", "ageAppearance": "Adult", "face": "Oval face",
        "hair": "Short black hair", "build": "Medium build", "wardrobe": "Grey jacket",
        "palette": "Cool grey and black", "threeView": "Neutral and upright",
        "expressions": ["Wary"], "poses": ["Reaching for the pass"],
    }
    costume = {**CHARACTER, "assetKey": "mei-uniform", "characterId": "mei", "description": "Dark conductor uniform"}
    lines = {1: [LINE, VOICEOVER], 2: [{**LINE, "text": "Ready to go."}, VOICEOVER]}
    scripts = {number: "\n".join(["INT. STATION - NIGHT", *(f"{line['speaker']}: {line['text']}" for line in dialogue)])
               for number, dialogue in lines.items()}
    calls, runs = {}, {}
    platform = APIClient(HTTP_AUTHORIZATION="Bearer test-director-platform")

    class DirectorPipeline(Pipeline):
        def complete(self, request, inp, *, result=None):
            if result is None and request.task_type in ("series_plan", "episode_script"):
                result = fake_result(request.task_type, inp)
                data = result.output["data"]
                if request.task_type == "series_plan":
                    data.update(characterDesigns=[design], assets=[SCENE, SECOND_SCENE, {**CHARACTER, "characterId": "mei"}])
                else:
                    data["script"] = scripts[inp["episodeNumber"]]
            return super().complete(request, inp, result=result)

    def agent_request(method, url, *, params, json, headers, **kwargs):
        if method == "GET":
            return httpx.Response(200, json=runs[url.rsplit("/", 1)[-1]])
        assert headers["Authorization"] == "Bearer test-director-runtime"
        assert (json["role"], json["stepVersion"], json["agentId"]) == ("director", "episode-breakdown-v3", director)
        assert json["sessionName"] == f"{project.pk}/director/{json['taskId']}"
        scope = {name: json[name] for name in ("projectId", "taskId", "schemaVersion")}
        response = platform.get(f'/internal/v1/executions/{json["executionId"]}/agent-context', scope)
        assert response.status_code == 200
        fixed = response.json()["fixedInput"]
        number = fixed["episodeNumber"]
        assert fixed["script"] == scripts[number]
        assert fixed["characterDesigns"] == [design]
        assert fixed["maxShotDurationMs"] == 4000
        assert "directorSessionByEpisode" not in fixed
        calls[number] = json["sessionName"]
        data = fake_result("episode_breakdown", fixed).output["data"]
        first, second = data["shots"]
        first.update(transition="cut", estimatedDurationMs=3500, dialogue=lines[number])
        second.update(transition="continue" if number == 1 else "cut")
        if number == 2:
            data["assets"] = [costume]
            for shot in data["shots"]:
                shot["assetKeys"] = ["pass", costume["assetKey"]]
        run = {
            "id": str(uuid4()), "agentId": director, "sessionId": str(uuid4()), "turnId": str(uuid4()),
            "turnNo": 1, "status": "succeeded", "deadlineAt": json["deadlineAt"], "error": None,
            "result": {"schemaVersion": json["stepVersion"], "data": data},
        }
        runs[run["id"]] = run
        return httpx.Response(202, json=run)

    monkeypatch.setattr(httpx, "request", agent_request)
    pipeline = DirectorPipeline()
    pipeline.scheduler.set_enabled(project.pk, True)
    pipeline.drive_managed_until(lambda: Task.objects.get(pk=root.pk).state == TaskState.COMPLETED)

    shots = list(Shot.objects.filter(episode__project=project).order_by("episode__number", "number"))
    assert len(shots) == 4
    assert [shot.spec["transition"] for shot in shots] == ["cut", "continue", "cut", "cut"]
    assert [shot.spec["dialogue"] for shot in shots] == [lines[1], [], lines[2], []]
    assert all(shot.spec["estimatedDurationMs"] <= 4000 for shot in shots)
    assert set(calls) == {1, 2} and calls[1] != calls[2]
    [(costume_request, costume_input)] = [
        call for call in pipeline.calls if call[0].task_type == "character_asset" and call[1].get("episodeNumber") == 2
    ]
    assert costume_input["asset"] == costume
    second_episode_images = [inp for request, inp in pipeline.calls
                             if request.task_type == "shot_image" and inp["episodeNumber"] == 2]
    assert len(second_episode_images) == 2
    selected = version_id(costume_request.execution_id, "chosen")
    assert all(any(ref["assetKey"] == costume["assetKey"] and ref["versionId"] == selected for ref in inp["assets"])
               for inp in second_episode_images)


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
    assert (root.input, root.state, root.child_total) == ({"idea": IDEA}, TaskState.WAITING, 3)
    assert project.pk == project_id and not project.schedule.enabled
    assert create_project(IDEA, project_id=str(project_id)) == (project, root)
    with pytest.raises(StateConflict):
        create_project("Different", project_id=project_id)
    assert Project.objects.count() == Task.objects.count() == 1


@pytest.mark.parametrize("handoff", [None, "Mei boards with the pass. The station attendant does not know where she went."])
def test_two_episodes_from_paused_idea_to_delivery(monkeypatch, settings, handoff):
    p = Pipeline()
    project, root = create_project(IDEA)
    p.idle()
    assert not p.calls and not Execution.objects.exists()
    p.scheduler.set_enabled(project.pk, True)
    p.idle()
    p.scheduler.set_enabled(project.pk, False)
    plan_requests = p.finish_type("series_plan", 1)
    assert Episode.objects.count() == 2
    assert p.scheduler.accept_workflow(plan_requests[0][0].execution_id).status == "already_processed"
    root.refresh_from_db()
    assert abs(root.progress - Decimal(1) / 3) < Decimal("0.000000000000000000000000001")
    assert not p.requests("scene_asset")
    p.scheduler.set_enabled(project.pk, True)
    p.idle()
    scenes = p.finish_type("scene_asset", 2)
    assert not p.requests("episode_script")
    [(character, character_input)] = p.finish_type("character_asset", 1)
    assert "episodeNumber" not in character_input
    chosen_character = version_id(character.execution_id, "chosen")
    chosen_scene = next(version_id(req.execution_id, "chosen") for req, inp in scenes
                        if inp["asset"]["assetKey"] == "station")

    for number in (1, 2):
        [(script_request, script_in)] = p.requests("episode_script")
        assert script_in["episodeNumber"] == number
        assert script_in["characters"] == [{"name": "Mei", "profile": "Conductor"}]
        if number == 2 and handoff:
            assert script_in["previousEpisodeHandoff"] == handoff
            # Retry a rejected draft. Both Agent roles read the same fixed context for the new execution.
            assert p.scheduler.submit_workflow_result(
                script_request.execution_id, Failed("script_review_limit", "The draft still requires changes"),
            ) == "applied"
            p.pending.pop(script_request.execution_id)
            p.scheduler.retry(project.pk, script_request.task_id)
            p.idle()
            [(retry, retry_input)] = p.requests("episode_script")
            assert retry.execution_id != script_request.execution_id
            assert retry_input == script_in
            script_request = retry
            settings.AGENT_PLATFORM_TOKEN = "test-agent-platform-token"
            agent = APIClient(HTTP_AUTHORIZATION="Bearer test-agent-platform-token")
            context = agent.get(f"/internal/v1/executions/{retry.execution_id}/agent-context", {
                "projectId": str(project.pk), "taskId": str(retry.task_id), "schemaVersion": v1.VERSION,
            })
            assert context.status_code == 200 and context.json()["fixedInput"] == script_in
        else:
            assert "previousEpisodeHandoff" not in script_in
        episode_task = Task.objects.get(task_type="make_episode", input__episodeNumber=number)
        assert set(episode_task.slots.values_list("key", flat=True)) == {
            "script", "breakdown", "assets", "images", "shots", "edit",
        }
        assert episode_task.children.count() == 1
        script_result = fake_result("episode_script", script_in)
        if number == 1 and handoff:
            script_result.output["data"]["nextEpisodeHandoff"] = handoff
        p.complete(script_request, script_in, result=script_result)
        p.idle()
        episode_task.refresh_from_db()
        assert abs(episode_task.progress - Decimal(1) / 6) < Decimal("0.000000000000000000000000001")
        [(_, breakdown_in)] = p.finish_type("episode_breakdown", 1)
        assert breakdown_in["script"] == Episode.objects.get(project=project, number=number).script
        if number == 1:
            # The first Worker leaves a durable, unclaimed dispatch via the normal scheduler.
            [first] = p.requests("prop_asset")
            assert first[1]["episodeNumber"] == 1
            def wrong_ref(execution, output):
                refs = fake_register(execution, output)
                refs["chosen"]["assetKey"] = "wrong"
                return refs

            req, inp = first
            before = Group.objects.count()
            result = fake_result(req.task_type, inp)
            with pytest.raises(PlanError, match="does not match"):
                p.scheduler.submit_workflow_result(req.execution_id, result, record_outputs=wrong_ref)
            assert Group.objects.count() == before
            assert Execution.objects.get(pk=req.execution_id).state == ExecutionState.ACCEPTED
            p.complete(*first)
            chosen_prop = version_id(first[0].execution_id, "chosen")
            assert p.scheduler.claim_next(schedule_id=project.pk) is not None
            assert Dispatch.objects.filter(kind=DispatchKind.LOCAL, delivered_at__isnull=True).exists()
            connection.close()
            p.scheduler = configured_scheduler()
            p.worker = Worker(p.scheduler, dispatch_workflow=p.accept)
            p.idle()
        else:
            assert "pass" in {asset["assetKey"] for asset in breakdown_in["assets"]}
            batch = episode_task.slots.get(key="assets").child
            assert batch.child_total == 0 and batch.state == TaskState.COMPLETED
            assert batch.completion_reason

        images = sorted(p.requests("shot_image"), key=lambda call: call[1]["shotNumber"])
        assert len(images) == 2
        for _, inp in images:
            refs = {ref["assetKey"]: ref["versionId"] for ref in inp["assets"]}
            assert refs["pass"] == chosen_prop
            assert refs["mei"] == chosen_character
            if inp["shot"]["sceneId"] == "station":
                assert refs["station"] == chosen_scene
        p.complete(*images[0])
        p.idle()
        assert not p.requests("shot_dialogue") and not p.requests("shot_video") and not p.requests("shot_sound")
        assert not Task.objects.filter(task_type="make_shot", input__episodeNumber=number).exists()
        p.complete(*images[1])
        p.idle()
        assert len(p.requests("shot_dialogue")) == 1
        for kind in ("shot_video", "shot_sound"):
            assert [inp["shotNumber"] for _, inp in p.requests(kind)] == [2]
        empty_dialogue = Task.objects.get(task_type="shot_dialogue", input__episodeNumber=number, input__shotNumber=2)
        assert empty_dialogue.state == TaskState.COMPLETED and empty_dialogue.completion_reason
        assert not Dispatch.objects.filter(execution__task=empty_dialogue, kind=DispatchKind.WORKFLOW).exists()

        dialogue = p.finish_type("shot_dialogue", 1)[0][0]
        videos = sorted(p.requests("shot_video"), key=lambda call: call[1]["shotNumber"])
        assert len(videos) == len(p.requests("shot_sound")) == 2
        first_video, tail_video = [inp for _, inp in videos]
        assert first_video["targetDurationMs"] == 3250
        assert [cue["audio"]["versionId"] for cue in first_video["lipSync"]] == [version_id(dialogue.execution_id, "line-1")]
        assert first_video["firstFrame"]["versionId"] == version_id(images[0][0].execution_id, "chosen")
        assert first_video["lastFrame"] == (tail_video["firstFrame"] if number == 1 else None)
        assert tail_video["lastFrame"] is None
        assert tail_video["targetDurationMs"] == 900 and tail_video["lipSync"] == []
        for task in episode_task.children.get(task_type="all_shots").children.all():
            assert task.child_total == 3
            cue_task = task.slots.get(key="dialogue").child
            for branch in ("video", "sound"):
                assert task.slots.get(key=branch).child.dependencies.get().prerequisite == cue_task

        p.finish_type("shot_video", 2)
        assert not p.requests("episode_edit")
        p.finish_type("shot_sound", 2)
        [(edit, edit_input)] = p.requests("episode_edit")
        assert not p.requests("episode_script")
        assert [shot["shotNumber"] for shot in edit_input["shots"]] == [1, 2]
        assert edit_input["shots"][0]["dialogue"][1]["audio"]["versionId"] == version_id(dialogue.execution_id, "line-2")
        assert edit_input["shots"][0]["dialogue"][0]["startMs"] == 100
        assert edit_input["shots"][0]["video"]["versionId"] == version_id(videos[0][0].execution_id, "main")
        if number == 2:
            assert edit_input["shots"][1]["sound"] == []

        if number == 1:
            # Fail after both the media registrar and the production projection write.
            def fail_completion(*args):
                assert Episode.objects.get(project=project, number=1).deliveries
                raise RuntimeError("completion failed")

            result = fake_result(edit.task_type, edit_input)
            before = Group.objects.count()
            with monkeypatch.context() as patch:
                patch.setattr(p.scheduler, "_complete", fail_completion)
                with pytest.raises(RuntimeError, match="completion failed"):
                    p.scheduler.submit_workflow_result(edit.execution_id, result, record_outputs=fake_register)
            assert Group.objects.count() == before
            assert Episode.objects.get(project=project, number=1).deliveries == {}
            assert Execution.objects.get(pk=edit.execution_id).state == ExecutionState.ACCEPTED

        p.finish_type("episode_edit", 1)
        episode = Episode.objects.get(project=project, number=number)
        assert {slot: ref["versionId"] for slot, ref in episode.deliveries.items()} == {
            slot: version_id(edit.execution_id, slot) for slot in v1.DELIVERY_KINDS
        }
        assert episode.shots.count() == 2
        first_shot = episode.shots.get(number=1)
        assert first_shot.image == first_video["firstFrame"]
        assert first_shot.video["video"] == edit_input["shots"][0]["video"]
        assert first_shot.dialogue == edit_input["shots"][0]["dialogue"]
        assert first_shot.sound == edit_input["shots"][0]["sound"]
        episode_task.refresh_from_db()
        assert episode_task.state == TaskState.COMPLETED and episode_task.progress == 1
        if number == 1:
            assert episode_task.output.get("nextEpisodeHandoff") == handoff

    root.refresh_from_db()
    project.refresh_from_db()
    assert root.state == TaskState.COMPLETED and root.progress == 1
    assert project.title == root.output["title"] and project.plan
    assert [item["deliveries"] for item in root.output["episodes"]] == [
        episode.deliveries for episode in project.episodes.all()
    ]
    assert Shot.objects.count() == 4
    assert not p.pending
    assert create_project(IDEA, project_id=project.pk) == (project, root)
    assert Schedule.objects.get(pk=project.pk).enabled


def test_continuation_waits_for_previous_shot_and_preserves_the_handoff(settings, monkeypatch):
    original = fake_result

    def three_shots(task_type, inputs):
        result = original(task_type, inputs)
        if task_type == "episode_breakdown":
            first, second = result.output["data"]["shots"]
            first["transition"] = second["transition"] = "cut"
            second["dialogue"] = [LINE, VOICEOVER]
            result.output["data"]["shots"].append({**second, "transition": "continue", "sourceOutMs": 3150})
        return result

    monkeypatch.setattr(__name__ + ".fake_result", three_shots)
    p = Pipeline()
    project, _ = create_project(IDEA)
    p.scheduler.set_enabled(project.pk, True)
    p.idle()
    for task_type, count in (
        ("series_plan", 1), ("character_asset", 1), ("scene_asset", 2), ("episode_script", 1),
        ("episode_breakdown", 1), ("prop_asset", 1), ("shot_image", 3),
    ):
        p.finish_type(task_type, count)

    shot_three = Task.objects.get(task_type="make_shot", input__shotNumber=3)
    shot_two = Task.objects.get(task_type="make_shot", input__shotNumber=2)
    assert list(shot_three.dependencies.values_list("prerequisite_id", flat=True)) == [shot_two.pk]
    assert {inp["shotNumber"] for _, inp in p.requests("shot_dialogue")} == {1, 2}
    assert shot_three.current_execution_id is None
    p.finish_type("shot_dialogue", 2)
    requests = {inp["shotNumber"]: (req, inp) for req, inp in p.requests("shot_video")}
    assert set(requests) == {1, 2}
    assert all(inp["firstFrame"] and inp["lastFrame"] is None for _, inp in requests.values())

    failed, _ = requests[2]
    assert p.scheduler.submit_workflow_result(failed.execution_id, Failed("bad_media", "Generation failed")) == "applied"
    p.pending.pop(failed.execution_id)
    p.idle(blocked=(("shot_video", "bad_media"),))
    shot_three.refresh_from_db()
    assert shot_three.current_execution_id is None

    p.scheduler.retry(project.pk, failed.task_id)
    p.idle()
    second, second_input = next((req, inp) for req, inp in p.requests("shot_video") if inp["shotNumber"] == 2)
    assert second.execution_id != failed.execution_id
    p.complete(second, second_input)
    p.idle()
    assert not p.requests("shot_dialogue")

    source_key = v1.production_asset_key(1, "video", shot_number=2)
    source_asset = AssetItem.objects.create(
        project=project, asset_key=source_key, kind="video", title="Second shot",
        episode=project.episodes.get(number=1), shot=Shot.objects.get(episode__project=project, number=2),
    )
    upload = ExecutionUpload.objects.create(
        execution_id=second.execution_id, slot="main", bucket="private-fixture", object_key="source.mp4",
        content_type="video/mp4", size_bytes=321,
    )
    source = AssetVersion.objects.create(
        id=version_id(second.execution_id, "main"), asset=source_asset, upload=upload, title="Selected take", etag="fixture",
    )
    settings.WORKFLOW_SERVICE_TOKEN = "continuation-test"

    def sign_source(selected, *, deadline_at):
        assert selected == upload
        return "http://minio:9000/private-fixture/source.mp4", deadline_at

    monkeypatch.setattr("studio.workflow_views.sign_preview", sign_source)
    p.finish_type("shot_sound", 2)
    [(third_dialogue, dialogue_input)] = p.requests("shot_dialogue")
    assert dialogue_input["shotNumber"] == 3
    p.complete(third_dialogue, dialogue_input)
    p.idle()
    third, third_input = next((req, inp) for req, inp in p.requests("shot_video") if inp["shotNumber"] == 3)
    assert third_input["firstFrame"] is None
    assert third_input["continuation"] == {
        "source": {"assetKey": source_key, "kind": "video", "versionId": str(source.pk)},
        "durationMs": 3250, "outMs": 3150,
    }
    client = APIClient(HTTP_AUTHORIZATION="Bearer continuation-test")

    def read_source(request):
        return client.post(f"/internal/v1/executions/{request.execution_id}/continuation-source", {
            "projectId": str(project.pk), "taskId": str(request.task_id),
            "executionId": str(request.execution_id), "schemaVersion": v1.VERSION,
        }, format="json")

    assert read_source(requests[1][0]).status_code == 404
    assert read_source(third).json()["versionId"] == str(source.pk)
    p.complete(third, third_input)
    assert read_source(third).status_code == 409
    p.complete(*requests[1])
    p.finish_type("shot_sound", 1)

    [(_, edit)] = p.requests("episode_edit")
    handoff = edit["shots"][2]["handoff"]
    assert handoff == {
        "source": edit["shots"][1]["video"], "frameMs": 3149, "outMs": 3150,
        "frame": {"assetKey": v1.production_asset_key(1, "handoff", shot_number=3), "kind": "image",
                  "versionId": version_id(third.execution_id, "handoff")},
    }


def test_invalid_result_blocks_before_recording_and_can_retry():
    p = Pipeline()
    project, _ = create_project(IDEA)
    p.scheduler.set_enabled(project.pk, True)
    p.idle()
    [(request, inp)] = p.requests("series_plan")
    invalid = fake_result(request.task_type, inp)
    invalid.output["data"]["episodes"] = []
    assert p.scheduler.submit_workflow_result(request.execution_id, invalid, record_outputs=fake_register) == "applied"
    task = Task.objects.get(pk=request.task_id)
    assert task.state == TaskState.WAITING and task.blocked_reason == "invalid_workflow_result"
    assert Execution.objects.get(pk=request.execution_id).state == ExecutionState.FAILED
    assert not Episode.objects.exists()
    assert not Group.objects.exists()
    project.refresh_from_db()
    assert project.plan is None
    p.scheduler.retry(project.pk, task.id)
    p.pending.pop(request.execution_id)
    p.idle()
    [(new_request, _)] = p.requests("series_plan")
    assert request.execution_id != new_request.execution_id
    assert p.scheduler.submit_workflow_result(request.execution_id, fake_result(request.task_type, inp)) == "expired"
    p.finish_type("series_plan", 1)
    assert project.episodes.count() == 2


def test_provider_busy_retries_after_confirmation_until_attempts_are_exhausted():
    p = Pipeline()
    project, _ = create_project(IDEA)
    p.scheduler.set_enabled(project.pk, True)
    p.idle()

    [(first, original_input)] = p.requests("series_plan")
    p.scheduler.register_provider_job(first.execution_id, "plan", "example", "remote-1")
    failure = Failed("provider_busy")
    assert p.scheduler.submit_workflow_result(first.execution_id, failure) == "applied"
    p.pending.pop(first.execution_id)
    task = Task.objects.get(pk=first.task_id)
    assert task.blocked_reason == PROVIDER_CHECK and task.retry_at is None
    assert p.scheduler.claim_next(schedule_id=project.pk) is None

    jobs = Execution.objects.get(pk=first.execution_id).provider_jobs
    p.scheduler.confirm_provider_jobs_inactive(first.execution_id, jobs=jobs)
    seen = {first.execution_id}
    for attempt in (2, 3):
        task.refresh_from_db()
        assert task.state == TaskState.WAITING and not task.blocked_reason
        assert task.retry_at > timezone.now()
        Task.objects.filter(pk=task.id).update(retry_at=timezone.now() - timedelta(seconds=1))
        p.idle()
        [(request, inputs)] = p.requests("series_plan")
        assert (request.task_id, inputs) == (task.id, original_input)
        assert request.execution_id not in seen
        seen.add(request.execution_id)
        assert p.scheduler.submit_workflow_result(request.execution_id, failure) == "applied"
        p.pending.pop(request.execution_id)
        task.refresh_from_db()
        assert task.attempt_count == attempt

    assert task.state == TaskState.WAITING and task.blocked_reason == "provider_busy"
    assert task.retry_at is None
    assert p.scheduler.claim_next(schedule_id=project.pk) is None
