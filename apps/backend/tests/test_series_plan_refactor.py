import json
from copy import deepcopy
from importlib import import_module
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from django.utils import timezone
from jsonschema import Draft202012Validator
from rest_framework.test import APIClient

from production.series_plan_workflow import art_plan_findings, visual_step
from production.services import create_project
from scheduler.models import Dispatch, DispatchKind, Task, TaskState
from scheduler.service import PROVIDER_CHECK
from scheduler.tasks import Failed
from scheduler.worker import WorkflowRequest, Worker, configured_scheduler
from studio.agent_workflows import advance_workflow


IDEA = "A conductor finds a train that stopped running twenty years ago."
STORY = {"title": "Night Service", "world": "A night train returns after twenty years.",
         "characters": [{"name": "Mei", "profile": "Conductor"}],
         "episodes": [{"title": "Last Train", "outline": "Mei boards the train."}]}
DESIGN = {
    "characterId": "mei", "name": "Mei", "ageAppearance": "Adult", "face": "Oval face",
    "hair": "Short black hair", "build": "Medium build", "wardrobe": "Grey jacket", "palette": "Cool grey and black",
    "threeView": "Neutral expression and upright stance", "expressions": ["Wary"], "poses": ["Reaching for a ticket"],
}
VISUAL = {"visualGuide": "Cool light and warm carriages.", "assets": [], "characterDesigns": [DESIGN]}
ISSUE = {"location": "Episode 1", "description": "No choice in the climax", "severity": "major",
         "evidence": "No choices", "impact": "No turn", "suggestion": "Give Mei a choice",
         "acceptance": "Add a choice", "afterExample": "Mei chooses to stay"}
APPROVED = {"decision": "PASS", "suggestions": [], "requiredChanges": []}
CHANGES = {"decision": "REVISE", "suggestions": [], "requiredChanges": [ISSUE]}


@pytest.mark.parametrize("has_voice", [False, True])
def test_registered_story_contract_accepts_optional_voice_description(monkeypatch, has_voice):
    workflows = Path(__file__).resolve().parents[3] / "workflows/n8n/t08"
    monkeypatch.syspath_prepend(str(workflows))
    writer_contracts = import_module("series_plan").ROLE_VERSIONS["screenwriter"]
    story = deepcopy(STORY)
    if has_voice:
        story["characters"][0]["voiceDescription"] = "成年女声，音色偏低，普通话发音清楚，语速平稳，态度克制。"
    Draft202012Validator(writer_contracts["series-plan-draft-v1"]).validate(story)
    Draft202012Validator(writer_contracts["series-plan-revision-v1"]).validate({
        "action": "revise", "rationale": "Keep the actor profile.", "draft": story,
    })


class AgentRuntime:
    def __init__(self, settings, monkeypatch):
        settings.SERIES_PLAN_AGENTS = {key: str(uuid4()) for key in ("writer", "reviewer", "artDirector")}
        settings.AGENT_SERVICE_URL = "http://agents:8010"
        settings.AGENT_RUN_TOKEN = "test-agent-runtime"
        settings.AGENT_PLATFORM_TOKEN = "test-agent-platform"
        monkeypatch.setattr(httpx, "request", self.request)
        self.platform = APIClient()
        self.platform.credentials(HTTP_AUTHORIZATION="Bearer test-agent-platform")
        self.scheduler = configured_scheduler()
        self.receipts = {}
        self.runs = {}
        self.art_fails = True
        self.drop_response = True
        self.revision = {"action": "revise", "rationale": "Give Mei a reason.", "draft": {**STORY, "title": "Final Train"}}
        self.art = VISUAL
        self.art_revision = None

    def request(self, method, url, *, params, json, headers, **options):
        assert headers["Authorization"] == "Bearer test-agent-runtime"
        assert not options["trust_env"]
        if method == "GET":
            run = self.runs[url.rsplit("/", 1)[-1]]
            assert params["schemaVersion"] == "1"
            return httpx.Response(200, json=run)

        execution_id = UUID(json["executionId"])
        assert self.scheduler.workflow_is_current(execution_id)
        scope = {name: json[name] for name in ("projectId", "taskId", "schemaVersion")}
        context_url = f"/internal/v1/executions/{execution_id}/agent-context"
        context = self.platform.get(context_url, scope)
        assert context.status_code == 200 and context.json()["active"]
        assert context.json()["fixedInput"]["idea"] == IDEA
        assert "agentBindings" not in context.json()["fixedInput"]
        key = execution_id, json["stepKey"]
        if key in self.receipts:
            previous, run = self.receipts[key]
            assert json == previous
            return httpx.Response(200, json=run)
        step = json["stepKey"].split(".")[-1]
        result = {"draft": STORY, "review": CHANGES, "revise": self.revision, "recheck": APPROVED, "art": self.art,
                  "art-revise": self.art_revision}[step]
        failed = step == "art" and self.art_fails
        if failed:
            reservation = self.platform.post(context_url, {**scope, "executionId": str(execution_id)}, format="json")
            assert reservation.status_code == 200 and reservation.json()["active"]
        run = {
            "id": str(uuid4()), "agentId": json["agentId"], "sessionId": str(uuid4()), "turnId": str(uuid4()),
            "turnNo": 2 if step in ("revise", "recheck", "art-revise") else 1,
            "status": "failed" if failed else "succeeded", "deadlineAt": json["deadlineAt"], "error": None,
            "result": None if failed else {"schemaVersion": json["stepVersion"], "data": result},
        }
        self.runs[run["id"]] = run
        self.receipts[key] = deepcopy(json), run
        if step == "draft" and self.drop_response:
            self.drop_response = False
            raise httpx.ReadTimeout("Agent accepted the run before the response was lost")
        return httpx.Response(202, json=run)

    def drive(self, predicate):
        # Use a fresh Worker to exercise recovery from storage, including a lost POST response.
        worker = Worker(configured_scheduler(), advance_workflow=advance_workflow)
        for _ in range(50):
            if predicate():
                return
            Dispatch.objects.filter(kind=DispatchKind.MANAGED, delivered_at__isnull=True).update(
                available_at=timezone.now(),
            )
            worker.tick()
        pytest.fail("Managed workflow did not reach the expected state")

    def steps(self):
        return [request["stepKey"] for request, _ in self.receipts.values()]


@pytest.mark.django_db(transaction=True)
def test_story_is_fixed_and_art_retries_without_replaying_it(settings, monkeypatch):
    agent = AgentRuntime(settings, monkeypatch)
    project, root = create_project(IDEA)
    assert root.definition_version == "2"
    agent.scheduler.set_enabled(project.pk, True)
    agent.drive(lambda: Task.objects.filter(task_type="series_story", current_execution__workflow_accepted_at__isnull=False).exists())
    story_execution = Task.objects.get(task_type="series_story").current_execution_id
    assert agent.scheduler.accept_workflow(story_execution).status == "not_ready"
    assert agent.scheduler.submit_workflow_result(story_execution, Failed("external")) == "not_accepted"

    agent.drive(lambda: Task.objects.filter(task_type="series_visual_plan", blocked_reason=PROVIDER_CHECK).exists())
    story = Task.objects.get(task_type="series_story")
    art = Task.objects.get(task_type="series_visual_plan")
    execution = art.current_execution
    assert story.state == TaskState.COMPLETED and art.input["plan"] == story.output
    assert not project.episodes.exists()
    art_dispatch = Dispatch.objects.get(execution=execution, kind=DispatchKind.MANAGED)
    assert art_dispatch.payload["input"] == {"idea": IDEA, "plan": story.output}
    assert agent.steps() == ["series-plan.draft", "series-plan.review", "series-plan.revise",
                             "series-plan.recheck", "series-plan.art"]
    requests = [request for request, _ in agent.receipts.values()]
    assert requests[2]["sessionName"] == requests[0]["sessionName"]
    assert requests[3]["sessionName"] == requests[1]["sessionName"]
    assert requests[2]["preserveTurns"] == requests[3]["preserveTurns"] == [1]
    assert requests[1]["stepVersion"] == requests[3]["stepVersion"] == "series-plan-review-v2"
    assert json.loads(requests[2]["prompt"].split("\n", 1)[1])["draftTurn"] == 1
    assert json.loads(requests[3]["prompt"].split("\n", 1)[1])["reviewTurn"] == 1
    assert story.attempt_count == 1

    agent.scheduler.confirm_provider_jobs_inactive(execution.id, jobs={})
    agent.scheduler.retry(project.pk, art.pk)
    agent.art_fails = False
    agent.drive(lambda: Task.objects.filter(task_type="global_assets").exists())
    assert agent.steps().count("series-plan.art") == 2
    first, retry = [request for request, _ in agent.receipts.values() if request["stepKey"] == "series-plan.art"]
    assert retry["executionId"] != first["executionId"]
    assert retry["sessionName"] == first["sessionName"] == f"{project.pk}/art-director/series-visual"
    assert retry["stepVersion"] == first["stepVersion"] == "series-plan-art-v2"
    assert len(agent.steps()) == 6
    project.refresh_from_db()
    assert project.plan == {**agent.revision["draft"], **VISUAL}
    assert list(project.episodes.values_list("title", flat=True)) == ["Last Train"]
    assert Task.objects.get(task_type="global_assets").input["visualGuide"] == VISUAL["visualGuide"]


@pytest.mark.django_db(transaction=True)
def test_review_limit_prevents_visual_child(settings, monkeypatch):
    agent = AgentRuntime(settings, monkeypatch)
    agent.revision = {"action": "retain", "rationale": "Keep the original."}
    project, _ = create_project(IDEA)
    agent.scheduler.set_enabled(project.pk, True)
    agent.drive(lambda: Task.objects.filter(task_type="series_story", blocked_reason="script_review_limit").exists())
    assert agent.steps() == ["series-plan.draft", "series-plan.review", "series-plan.revise"]
    assert not Task.objects.filter(task_type="series_visual_plan").exists()
    assert not project.episodes.exists()


@pytest.mark.django_db(transaction=True)
def test_existing_projects_keep_their_definition_and_bindings(settings, monkeypatch):
    old, old_root = create_project(IDEA)
    agent = AgentRuntime(settings, monkeypatch)
    new, new_root = create_project(IDEA)
    bindings = settings.SERIES_PLAN_AGENTS
    settings.SERIES_PLAN_AGENTS = {key: str(uuid4()) for key in bindings}
    assert create_project(IDEA, project_id=old.pk) == (old, old_root)
    assert create_project(IDEA, project_id=new.pk) == (new, new_root)
    assert new_root.input["agentBindings"] == bindings
    agent.scheduler.set_enabled(old.pk, True)
    dispatches = []
    worker = Worker(agent.scheduler, dispatch_workflow=dispatches.append)
    while worker.tick():
        pass
    assert [(item.name, item.definition_version) for item in dispatches] == [("series_plan", "1")]


def test_story_checkpoint_from_before_upgrade_keeps_its_review_version(monkeypatch):
    request = WorkflowRequest("series_story", uuid4(), uuid4(), "series_story", "1", uuid4(), timezone.now())
    sent = []

    def submit(method, path, request, *, data):
        sent.append(data)
        return {"id": str(uuid4())}

    monkeypatch.setattr("studio.agent_workflows._request", submit)
    checkpoint = {"results": {"draft": {"turnNo": 1, "data": STORY}}}
    updated = advance_workflow(request, {"agentBindings": {"reviewer": str(uuid4())}}, checkpoint)
    assert sent[0]["stepVersion"] == "series-plan-review-v1"
    assert "publishedScriptReview" not in updated


def test_art_plan_findings_flag_one_shot_specs_but_keep_the_idea():
    idea = "A 9:16 drama about a yellow paper plane. The station sign is exactly 2m wide."
    plan = {"characters": [{"name": "Mei", "profile": "Conductor"}]}
    art = {
        "visualGuide": "Warm amber #FFD9A1 against cool shadows.",
        "assets": [
            {"assetKey": "scene:platform", "kind": "scene", "title": "Platform",
             "description": "A 2m station sign. Mei stands 1.1m from the switch, measurable at pixel level."},
            {"assetKey": "prop:plane", "kind": "prop", "title": "Plane",
             "description": "A yellow paper plane shown from three angles: 三角度 layout, wingspan ~12cm."},
            {"assetKey": "character:mei", "kind": "character", "title": "Mei",
             "description": "Mei wears a navy coat."},
        ],
    }
    findings = {(item["target"], item["text"]) for item in art_plan_findings(idea, plan, art)}
    assert findings == {
        ("visualGuide", "#FFD9A1"), ("scene:platform", "1.1m"), ("scene:platform", "Mei"),
        ("prop:plane", "12cm"), ("prop:plane", "三角度"),
    }
    assert art_plan_findings(idea, plan, {"visualGuide": "Warm light.", "assets": art["assets"][2:]}) == []


@pytest.mark.django_db(transaction=True)
def test_art_plan_with_one_shot_specs_is_revised_once_in_the_same_session(settings, monkeypatch):
    agent = AgentRuntime(settings, monkeypatch)
    agent.art_fails = False
    scene = {"assetKey": "scene:train", "kind": "scene", "title": "Night train",
             "description": "Mei stands by the door, 1.1m from the window."}
    agent.art = {**VISUAL, "visualGuide": "Warm carriages #FFD700.", "assets": [scene]}
    agent.art_revision = {**VISUAL, "visualGuide": "Warm yellow carriages.", "assets": [
        {**scene, "description": "An empty carriage with the door beside a window."},
    ]}
    project, _ = create_project(IDEA)
    agent.scheduler.set_enabled(project.pk, True)
    agent.drive(lambda: Task.objects.filter(task_type="global_assets").exists())

    assert agent.steps()[-2:] == ["series-plan.art", "series-plan.art-revise"]
    art_request, revise_request = [request for request, _ in agent.receipts.values()][-2:]
    assert revise_request["sessionName"] == art_request["sessionName"]
    assert revise_request["stepVersion"] == "series-plan-art-v2" and revise_request["preserveTurns"] == [1]
    findings = {(item["target"], item["text"]) for item in json.loads(revise_request["prompt"].split("\n", 1)[1])["findings"]}
    assert findings == {("visualGuide", "#FFD700"), ("scene:train", "1.1m"), ("scene:train", "Mei")}
    project.refresh_from_db()
    assert project.plan["visualGuide"] == "Warm yellow carriages."
    assert Task.objects.get(task_type="global_assets").input["assets"] == agent.art_revision["assets"]


@pytest.mark.parametrize("assets", [
    [],
    [{"assetKey": "prop:other", "kind": "prop", "title": "Clue", "description": "An old key."}],
])
def test_art_plan_revision_cannot_drop_or_rename_an_existing_asset(assets):
    original = {"assetKey": "prop:clue", "kind": "prop", "title": "Clue", "description": "A 12cm key."}
    result = visual_step({
        "art": {"turnNo": 1, "data": {"visualGuide": "Neutral", "assets": [original]}},
        "art-revise": {"turnNo": 2, "data": {"visualGuide": "Neutral", "assets": assets}},
    })
    assert isinstance(result, Failed) and result.error_code == "series_art_revision_inventory_changed"


def test_visual_plan_replays_the_pre_upgrade_art_request(monkeypatch):
    request = WorkflowRequest("series_visual_plan", uuid4(), uuid4(), "series_visual_plan", "1", uuid4(), timezone.now())
    # Simulate the existing receipt for the first art request with the response lost before checkpointing.
    expected = (
        "依据固定输入中的 Idea 和已采用稿 plan，交付 visualGuide 和 assets。每个 assetKey 必须唯一。"
        " 为场景描述入口、通道、关键陈设的相对位置及必须可见的剧情区域。"
        "若关键区域确实需要补拍反向视角，在场景中额外填写 reverseViewPrompt，描述必须看见的区域。"
    )
    accepted_id = str(uuid4())

    def replay(method, path, request, *, data):
        assert method == "POST" and data["stepKey"] == "series-plan.art"
        assert data["prompt"] == expected
        return {"id": accepted_id}

    monkeypatch.setattr("studio.agent_workflows._request", replay)
    inputs = {"agentBindings": {"artDirector": str(uuid4())}, "imageReviewer": str(uuid4())}
    assert advance_workflow(request, inputs, {})["runId"] == accepted_id


def test_episode_breakdown_replays_the_pre_upgrade_director_request(monkeypatch):
    request = WorkflowRequest("episode_breakdown", uuid4(), uuid4(), "episode_breakdown", "2", uuid4(), timezone.now())
    expected = (
        "根据固定的采用剧本、视觉规范和素材，按演出顺序拆成 shots。"
        "每镜 description 写清动作从什么画面开始、主要可见动作和结束状态。"
        "每镜 estimatedDurationMs 不得超过固定输入 maxShotDurationMs。"
        "预计超限就在原台词的自然停顿或动作落定处拆分，再逐镜估时。"
        "每镜填写 sceneId、assetKeys、dialogue、sound 和 transition。"
        "第一镜和普通切镜填 cut，只有从上一段实际画面接拍时填 continue。"
        "需要从上一镜较早剪辑点接拍时填写 sourceOutMs，保留上一镜的对白。"
        "沿用已有素材的 assetKey，在 assets 中只列本集必须新增的素材。"
        "人物出现需要单独保留的新造型时，为该造型分配新 assetKey。"
        "若新增场景的剧情必用区域在全貌中被遮挡，可用 reverseViewPrompt 写明需要补拍的方向与区域。"
    )
    accepted_id = str(uuid4())

    def replay(method, path, request, *, data):
        assert method == "POST" and data["stepKey"] == "episode-breakdown.plan"
        assert data["prompt"] == expected
        assert data["sessionName"] == f"{request.execution_id}/director"
        return {"id": accepted_id}

    monkeypatch.setattr("studio.agent_workflows._request", replay)
    assert advance_workflow(request, {"episodeBreakdownAgents": {"director": str(uuid4())}}, {})["runId"] == accepted_id


def test_director_session_follows_the_episode_task_across_executions(monkeypatch):
    project, task, other_task = uuid4(), uuid4(), uuid4()
    requests = []

    def submit(method, path, request, *, data):
        requests.append(data)
        return {"id": str(uuid4())}

    monkeypatch.setattr("studio.agent_workflows._request", submit)
    inputs = {"episodeBreakdownAgents": {"director": str(uuid4())},
              "directorSessionByEpisode": True, "characterDesigns": []}
    for task_id in (task, task, other_task):
        request = WorkflowRequest("episode_breakdown", project, task_id, "episode_breakdown", "1",
                                  uuid4(), timezone.now())
        advance_workflow(request, inputs, {})
    assert [run["sessionName"] for run in requests] == [
        f"{project}/director/{task}", f"{project}/director/{task}", f"{project}/director/{other_task}",
    ]
    assert len({run["executionId"] for run in requests}) == 3
    assert all(run["stepVersion"] == "episode-breakdown-v3" for run in requests)
