import json
from copy import deepcopy
from uuid import UUID, uuid4

import httpx
import pytest
from django.utils import timezone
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


class AgentRuntime:
    def __init__(self, settings, monkeypatch):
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
        assert "positions" not in context.json()["fixedInput"]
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
        if failed:
            run["error"] = {"code": "invalid_model_output", "detail": "$.characterDesigns expected array"}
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
    assert root.definition_version == "3"
    agent.scheduler.set_enabled(project.pk, True)
    agent.drive(lambda: Task.objects.filter(task_type="series_story", current_execution__workflow_accepted_at__isnull=False).exists())
    story_execution = Task.objects.get(task_type="series_story").current_execution_id
    assert agent.scheduler.accept_workflow(story_execution).status == "not_ready"
    assert agent.scheduler.submit_workflow_result(story_execution, Failed("external")) == "not_accepted"

    agent.drive(lambda: Task.objects.filter(task_type="series_visual_plan", blocked_reason=PROVIDER_CHECK).exists())
    story = Task.objects.get(task_type="series_story")
    art = Task.objects.get(task_type="series_visual_plan")
    execution = art.current_execution
    assert "$.characterDesigns expected array" in execution.result["message"]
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
    assert retry["sessionName"] == first["sessionName"] == f"{art.pk}/art_director"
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


@pytest.mark.django_db(transaction=True)
def test_identical_looking_characters_keep_separate_profiles_in_one_art_revision(settings, monkeypatch):
    agent = AgentRuntime(settings, monkeypatch)
    agent.art_fails = False
    twin = {"name": "Mirror Mei", "profile": "Looks identical to Mei."}
    agent.revision["draft"] = {**STORY, "characters": [*STORY["characters"], twin]}
    scene = {"assetKey": "station", "kind": "scene", "title": "Station", "description": "Empty station"}
    agent.art = {**VISUAL, "assets": [scene], "visualGuide": "A cool tone #112233"}
    mirror = {**DESIGN, "name": twin["name"], "characterId": "mirror"}
    costumes = [{"assetKey": "look:" + person["characterId"], "title": person["name"], "kind": "character",
                 "characterId": person["characterId"], "description": "Grey jacket"} for person in [DESIGN, mirror]]
    agent.art_revision = {**VISUAL, "characterDesigns": [DESIGN, mirror], "assets": [scene, *costumes]}
    project, _ = create_project(IDEA)
    agent.scheduler.set_enabled(project.pk, True)
    agent.drive(lambda: Task.objects.filter(task_type="global_assets").exists())

    art, revision = [request for request, _ in agent.receipts.values()][-2:]
    assert agent.steps()[-2:] == ["series-plan.art", "series-plan.art-revise"]
    assert json.loads(art["prompt"].split("\n", 1)[1])["characterNames"] == ["Mei", "Mirror Mei"]
    assert revision["sessionName"] == art["sessionName"] and revision["preserveTurns"] == [1]
    feedback = json.loads(revision["prompt"].split("\n", 1)[1])
    assert feedback["missingCharacters"] == ["Mirror Mei"]
    assert feedback["draftTurn"] == 1 and "Grey jacket" not in revision["prompt"]
    assert feedback["findings"][0]["text"] == "#112233"
    project.refresh_from_db()
    assert project.plan["characterDesigns"] == [DESIGN, mirror]
    assert project.plan["assets"] == [scene, *costumes]


def test_missing_profiles_are_reported_once_even_when_idea_names_them_and_findings_are_full():
    inputs = {"idea": "Mei", "plan": STORY}
    draft = {**VISUAL, "characterDesigns": [], "visualGuide": " ".join(f"{i}cm" for i in range(20))}
    results = {"art": {"turnNo": 7, "data": draft}}
    step = visual_step(results, inputs)
    assert step.key == "art-revise" and step.preserve == (7,)
    assert json.loads(step.prompt.split("\n", 1)[1])["missingCharacters"] == ["Mei"]
    failed = visual_step({**results, "art-revise": {"data": draft}}, inputs)
    assert failed.error_code == "invalid_series_art" and "Mei" in failed.message


@pytest.mark.parametrize("change", ["rename", "drop", "new_prop", "new_character", "reassign", "extra_costume"])
def test_profile_repair_cannot_replace_identities_or_expand_unrelated_inventory(change):
    inputs = {"idea": IDEA, "plan": {"characters": [{"name": "Mei"}, {"name": "Twin"}]}}
    costume = {"assetKey": "uniform", "kind": "character", "title": "Uniform",
               "characterId": "mei", "description": "Grey"}
    original = {**VISUAL, "assets": [costume]}
    other = {**DESIGN, "characterId": "twin", "name": "Twin"}
    fixed = deepcopy({**original, "characterDesigns": [DESIGN, other]})
    if change == "rename":
        fixed["assets"][0]["title"] = "Different"
    if change == "drop":
        fixed["assets"] = []
    if change == "new_prop":
        fixed["assets"].append({"assetKey": "extra", "kind": "prop", "title": "Key", "description": "Old key"})
    if change == "new_character":
        fixed["characterDesigns"].append({**DESIGN, "characterId": "other", "name": "Other"})
    if change == "reassign":
        fixed["assets"][0]["characterId"] = "twin"
    if change == "extra_costume":
        fixed["assets"].append({**costume, "assetKey": "extra"})
    outcome = visual_step({"art": {"turnNo": 1, "data": original}, "art-revise": {"data": fixed}}, inputs)
    assert outcome.error_code == "series_art_revision_inventory_changed"


@pytest.mark.parametrize("assets", [
    [],
    [{"assetKey": "prop:other", "kind": "prop", "title": "Clue", "description": "An old key."}],
])
def test_art_plan_revision_cannot_drop_or_rename_an_existing_asset(assets):
    original = {"assetKey": "prop:clue", "kind": "prop", "title": "Clue", "description": "A 12cm key."}
    result = visual_step({
        "art": {"turnNo": 1, "data": {"visualGuide": "Neutral", "characterDesigns": [], "assets": [original]}},
        "art-revise": {"turnNo": 2, "data": {"visualGuide": "Neutral", "characterDesigns": [], "assets": assets}},
    }, {"idea": IDEA})
    assert isinstance(result, Failed) and result.error_code == "series_art_revision_inventory_changed"


def test_director_session_follows_the_episode_task_across_executions(monkeypatch):
    project, task, other_task = uuid4(), uuid4(), uuid4()
    requests = []

    def submit(method, path, request, *, data):
        requests.append(data)
        return {"id": str(uuid4())}

    monkeypatch.setattr("studio.agent_workflows._request", submit)
    inputs = {"positions": {"director": str(uuid4())}, "nativeSpeakers": []}
    for task_id in (task, task, other_task):
        request = WorkflowRequest("episode_breakdown", project, task_id, "episode_breakdown", "1",
                                  uuid4(), timezone.now())
        advance_workflow(request, inputs, {})
    assert [run["sessionName"] for run in requests] == [
        f"{task}/director", f"{task}/director", f"{other_task}/director",
    ]
    assert len({run["executionId"] for run in requests}) == 3
    assert all(run["stepVersion"] == "episode-breakdown-v4" for run in requests)
