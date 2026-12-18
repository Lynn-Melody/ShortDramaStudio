"""Human review nodes wired into the production workflows, driven with Agent and media fixtures."""

import json
from copy import deepcopy
from uuid import UUID, uuid4

import httpx
import pytest
from django.utils import timezone

from media.models import AssetVersion, ExecutionUpload
from media.workflow_outputs import prepare_workflow_outputs
from production import human_review
from production.models import HumanReview, Project, Shot
from production.services import create_project
from production.tasks import GlobalAssets
from scheduler.models import Dispatch, DispatchKind, ExecutionState, Task, TaskState
from scheduler.worker import Worker, configured_scheduler
from studio.agent_workflows import advance_workflow
from test_episode_visual_workflow import IDEA as EPISODE_IDEA, drive as drive_episode
from test_global_visual_workflow import PASS, SIDE_ISSUE, Runtime
from test_series_plan_refactor import APPROVED, IDEA, STORY, AgentRuntime
from test_shot_image_workflow import ShotImageRuntime


pytestmark = pytest.mark.django_db(transaction=True)
MANUAL = {"decision": "manual", "issues": [{**SIDE_ISSUE, "view": "prop", "criterion": "结构崩坏"}]}
UNCITED = {"decision": "revise", "issues": [{**SIDE_ISSUE, "view": "prop", "criterion": "细节偏好"}]}
FRONT_CHECK = "Full body is visible from the front."
SIDE_REVISE = {"decision": "revise", "issues": [{**SIDE_ISSUE, "criterion": "结构崩坏"}]}


def pending(**filters):
    return HumanReview.objects.filter(state=HumanReview.State.PENDING, **filters)


def decide(decision, comment=""):
    review = pending().get()
    return human_review.decide(review.project, review.pk, decision, comment, scheduler=configured_scheduler())


def slot(upload_id):
    return ExecutionUpload.objects.get(pk=upload_id).slot


# 全剧故事定稿


class StoryRuntime(AgentRuntime):
    def __init__(self, settings, monkeypatch):
        super().__init__(settings, monkeypatch)
        self.art_fails = False
        self.human_revisions = 0
        self.human_action = "revise"

    def request(self, method, url, *, params, json, headers, **options):
        if method == "POST" and json["stepKey"] == "series-plan.human-revise":
            key = UUID(json["executionId"]), json["stepKey"]
            if key not in self.receipts:
                self.human_revisions += 1
                draft = {**STORY, "title": f"Human Draft {self.human_revisions}"}
                run = {
                    "id": str(uuid4()), "agentId": json["agentId"], "sessionId": str(uuid4()), "turnId": str(uuid4()),
                    "turnNo": 2 + self.human_revisions, "status": "succeeded", "deadlineAt": json["deadlineAt"],
                    "error": None, "result": {"schemaVersion": json["stepVersion"], "data": {
                        "action": self.human_action, "rationale": "Follow the comment.",
                        **({"draft": draft} if self.human_action == "revise" else {}),
                    }},
                }
                self.runs[run["id"]] = run
                self.receipts[key] = deepcopy(json), run
            return httpx.Response(202, json=self.receipts[key][1])
        return super().request(method, url, params=params, json=json, headers=headers, **options)

    def requests(self, step):
        return [request for request, _ in self.receipts.values() if request["stepKey"] == f"series-plan.{step}"]


def test_story_is_held_after_script_review_and_revised_in_the_screenwriters_session(settings, monkeypatch):
    settings.HUMAN_REVIEW = frozenset({"seriesStory"})
    agent = StoryRuntime(settings, monkeypatch)
    project, root = create_project(IDEA)
    agent.scheduler.set_enabled(project.pk, True)
    agent.drive(lambda: pending().exists())

    plan = Task.objects.get(task_type="series_plan")
    story = Task.objects.get(task_type="series_story")
    assert plan.input["humanReview"] == story.input["humanReview"] == {"seriesStory": True}
    assert story.state == TaskState.WAITING and story.hold_reason == "human_review"
    first = pending().get()
    reviewed = agent.revision["draft"]
    assert (first.kind, first.round, first.subject) == ("series_story", 1, {"draftTurn": 2})
    assert first.context == {"story": reviewed, "aiReview": APPROVED, "previousComment": None}
    assert agent.steps() == ["series-plan.draft", "series-plan.review", "series-plan.revise", "series-plan.recheck"]
    dispatch = Dispatch.objects.get(execution=story.current_execution, kind=DispatchKind.MANAGED)
    assert dispatch.payload["input"] == {"idea": IDEA}

    decide("revise", "Let Mei choose.")
    agent.drive(lambda: pending(round=2).exists())
    second = pending().get()
    assert second.subject == {"draftTurn": 3}
    assert second.context == {
        "story": {**STORY, "title": "Human Draft 1"}, "aiReview": APPROVED, "previousComment": "Let Mei choose.",
    }
    decide("revise", "Sharpen the ending.")
    agent.drive(lambda: pending(round=3).exists())
    assert pending().get().subject == {"draftTurn": 4}

    draft = agent.requests("draft")[0]
    first_human, second_human = agent.requests("human-revise")
    assert first_human["sessionName"] == second_human["sessionName"] == draft["sessionName"]
    assert first_human["stepVersion"] == "series-plan-revision-v1"
    assert first_human["preserveTurns"] == [2] and second_human["preserveTurns"] == [3]
    assert json.loads(first_human["prompt"].split("\n", 1)[1]) == {"draftTurn": 2, "humanComment": "Let Mei choose."}
    assert "voiceDescription" in first_human["prompt"]
    # Human revisions return to the person directly, without another script review.
    assert agent.steps().count("series-plan.recheck") == 1 and len(agent.requests("review")) == 1

    decide("approve")
    agent.drive(lambda: Task.objects.filter(task_type="series_visual_plan").exists())
    story.refresh_from_db()
    assert story.state == TaskState.COMPLETED and story.output == {**STORY, "title": "Human Draft 2"}
    visual = Task.objects.get(task_type="series_visual_plan")
    assert visual.input["plan"] == story.output and "humanReview" not in visual.input
    assert not pending().exists() and root.input["humanReview"]["seriesStory"] is True


def test_story_human_revision_must_change_the_draft(settings, monkeypatch):
    settings.HUMAN_REVIEW = frozenset({"seriesStory"})
    agent = StoryRuntime(settings, monkeypatch)
    project, _ = create_project(IDEA)
    agent.scheduler.set_enabled(project.pk, True)
    agent.drive(lambda: pending().exists())
    agent.human_action = "retain"
    decide("revise", "Let Mei choose.")
    agent.drive(lambda: Task.objects.filter(
        task_type="series_story", blocked_reason="story_human_revision_retained").exists())
    assert not pending().exists() and HumanReview.objects.count() == 1


def test_story_review_blocks_keep_failing_before_any_hold(settings, monkeypatch):
    settings.HUMAN_REVIEW = frozenset({"seriesStory"})
    agent = StoryRuntime(settings, monkeypatch)
    agent.revision = {"action": "retain", "rationale": "Keep the original."}
    project, _ = create_project(IDEA)
    agent.scheduler.set_enabled(project.pk, True)
    agent.drive(lambda: Task.objects.filter(task_type="series_story", blocked_reason="script_review_limit").exists())
    assert not HumanReview.objects.exists()


def test_story_without_the_node_completes_as_before(settings, monkeypatch):
    agent = StoryRuntime(settings, monkeypatch)
    project, root = create_project(IDEA)
    agent.scheduler.set_enabled(project.pk, True)
    agent.drive(lambda: Task.objects.filter(task_type="series_visual_plan").exists())
    assert root.input["humanReview"] == {"seriesStory": False, "characterFront": False, "aiReviewOverride": False}
    assert "humanReview" not in Task.objects.get(task_type="series_plan").input
    assert Task.objects.get(task_type="series_story").output == agent.revision["draft"]
    assert not HumanReview.objects.exists()


# 人物正面基准与 AI 成图审核阻塞裁决


class AssetRuntime(Runtime):
    def __init__(self, settings, monkeypatch, tmp_path):
        super().__init__(settings, monkeypatch, tmp_path)
        self.fail_first_generation = False
        self.plans = []
        self.writer_requests = []

    def media_request(self, url, *, json, headers, **options):
        if url.endswith("/generate"):
            self.plans.append(json["plan"])
        return super().media_request(url, json=json, headers=headers, **options)

    def agent_request(self, method, url, *, params, json, headers, **options):
        response = super().agent_request(method, url, params=params, json=json, headers=headers, **options)
        if method == "POST" and json["role"] == "art_director":
            self.writer_requests.append(json)
            for item in self.runs[response.json()["id"]]["result"]["data"]["views"]:
                if item["view"] == "front":
                    item["checks"] = [FRONT_CHECK]
        return response

    def schedule(self, kind, *nodes):
        asset = {"assetKey": f"fixture-{kind}", "kind": kind, "title": f"Test {kind}",
                 "description": "A fixed design requirement"}
        schedule, _ = self.scheduler.create_schedule(GlobalAssets, {
            "assets": [asset], "visualGuide": "warm interiors", "assetPromptAgents": self.prompt_agents,
            "imageProduction": {"agent": str(uuid4())}, "humanReview": {node: True for node in nodes},
        })
        Project.objects.create(schedule=schedule, idea="Image review test")
        self.scheduler.set_enabled(schedule.pk, True)
        return schedule

    def views(self):
        return [plan["viewStep"] for plan in self.plans]

    def brief(self, index):
        return json.loads(self.writer_requests[index]["prompt"].split("\n", 1)[1])


def drive(until):
    for _ in range(80):
        if until():
            return
        Dispatch.objects.filter(kind=DispatchKind.MANAGED, delivered_at__isnull=True).update(available_at=timezone.now())
        Worker(configured_scheduler(), advance_workflow=advance_workflow,
               managed_prepare_outputs=prepare_workflow_outputs).tick()
    pytest.fail("The workflow did not reach the expected state")


def task_of(kind):
    return Task.objects.get(task_type=f"{kind}_asset")


def completed(kind):
    return lambda: Task.objects.filter(task_type=f"{kind}_asset", state=TaskState.COMPLETED).exists()


def blocked(kind):
    return lambda: Task.objects.filter(task_type=f"{kind}_asset").exclude(blocked_reason="").exists()


def test_character_front_is_held_revised_in_place_and_then_fixes_side_and_back(settings, monkeypatch, tmp_path):
    runtime = AssetRuntime(settings, monkeypatch, tmp_path)
    runtime.schedule("character", "characterFront")
    runtime.programmed_reviews[:] = [PASS]
    drive(lambda: pending().exists())

    task = task_of("character")
    assert task.hold_reason == "human_review" and task.input["humanReview"] == {"characterFront": True}
    assert runtime.views() == ["r0-front"]
    first = pending().get()
    front_prompt = runtime.plans[0]["instructions"]
    assert first.kind == "character_front" and first.round == 1
    assert first.subject == {"uploadId": first.subject["uploadId"], "assetKey": "fixture-character"}
    assert ExecutionUpload.objects.get(pk=first.subject["uploadId"]).execution_id == first.execution_id
    assert first.context == {"title": "Test character", "prompt": front_prompt, "checks": [FRONT_CHECK],
                             "previousComment": None}

    decide("revise", "Rounder face.")
    drive(lambda: pending(round=2).exists())
    assert runtime.views() == ["r0-front", "r0-front"]
    original, revision = runtime.writer_requests
    assert revision["sessionName"] == original["sessionName"] and revision["preserveTurns"] == [1]
    brief = runtime.brief(1)
    assert list(brief["views"]) == ["front"] and brief["repairCandidateViews"] == ["front"]
    assert brief["imageReviewIssues"] == [{"view": "front", "source": "human_review", "comment": "Rounder face."}]
    assert brief["approvedChecks"] == {"front": [FRONT_CHECK]}
    [rejected] = runtime.plans[1]["references"]
    assert slot(rejected["uploadId"]) == "h-r0-front"
    second = pending().get()
    assert second.subject["uploadId"] != first.subject["uploadId"] and slot(second.subject["uploadId"]) == "r0-front"
    assert second.context["previousComment"] == "Rounder face." and second.context["checks"] == [FRONT_CHECK]

    decide("approve")
    drive(completed("character"))
    task.refresh_from_db()
    assert runtime.views() == ["r0-front", "r0-front", "r0-side", "r0-back"]
    approved = runtime.plans[2]["references"][0]["uploadId"]
    assert runtime.plans[3]["references"][0]["uploadId"] == approved
    approved_upload = ExecutionUpload.objects.get(pk=approved)
    assert approved_upload.slot == "h-r0-front" and approved_upload.execution_id == task.current_execution_id
    original_front = ExecutionUpload.objects.get(pk=second.subject["uploadId"])
    assert runtime.storage.objects[approved_upload.object_key] == runtime.storage.objects[original_front.object_key]
    version = AssetVersion.objects.get()
    assert version.upload.slot == "r0-sheet" and version.upload.execution_id == task.current_execution_id
    assert task.completion_reason == "" and len(runtime.writer_requests) == 2
    assert list(HumanReview.objects.order_by("round").values_list("decision", flat=True)) == ["revise", "approve"]


@pytest.mark.parametrize("revisions", [4, 9])
def test_many_front_revisions_still_complete_within_the_record_limits(revisions, settings, monkeypatch, tmp_path):
    runtime = AssetRuntime(settings, monkeypatch, tmp_path)
    runtime.schedule("character", "characterFront")
    runtime.programmed_reviews[:] = [SIDE_REVISE, PASS]
    drive(lambda: pending().exists())
    for round_no in range(2, revisions + 2):
        decide("revise", f"Front change {round_no}.")
        drive(lambda round_no=round_no: pending(round=round_no).exists())
    decide("approve")
    drive(completed("character"))
    production = task_of("character").output["imageProduction"]
    # Every front, side and back, then the side again after one automatic rework: paid for by the human decisions.
    assert len(production["images"]) == revisions + 1 + 3 and len(production["candidates"]) == 2
    assert production["humanRounds"] == revisions + 1


def test_records_beyond_one_automatic_rework_need_human_rounds():
    from contracts import production_v1 as v1
    from rest_framework.exceptions import ValidationError

    record = {"uploadId": str(uuid4())}
    assert v1.validated(v1.ImageProductionResult, {"images": [record] * 6, "candidates": [record] * 2})
    with pytest.raises(ValidationError):
        v1.validated(v1.ImageProductionResult, {"images": [record] * 7, "candidates": [record]})
    assert v1.validated(v1.ImageProductionResult, {"images": [record] * 7, "candidates": [record], "humanRounds": 1})


@pytest.mark.parametrize("override", [False, True])
def test_full_sheet_review_cannot_send_an_approved_front_back(override, settings, monkeypatch, tmp_path):
    runtime = AssetRuntime(settings, monkeypatch, tmp_path)
    runtime.schedule("character", "characterFront", *(("aiReviewOverride",) if override else ()))
    front_issue = {**SIDE_ISSUE, "view": "front", "criterion": "结构崩坏"}
    runtime.programmed_reviews[:] = [{"decision": "revise", "issues": [front_issue]}, PASS]
    drive(lambda: pending().exists())
    decide("approve")
    if not override:
        drive(blocked("character"))
        task = task_of("character")
        assert task.current_execution.result["error_code"] == "image_review_needs_confirmation"
        assert runtime.views() == ["r0-front", "r0-side", "r0-back"] and not AssetVersion.objects.exists()
        return

    drive(lambda: pending(kind="image_review_override").exists())
    review = pending().get()
    assert review.round == 1 and slot(review.subject["uploadId"]) == "r0-sheet"
    assert review.context["aiReview"] == {"decision": "revise", "issues": [front_issue]}
    assert review.context["history"] == [{"source": "human", "kind": "character_front", "round": 1,
                                          "decision": "approve", "comment": ""}]
    decide("redo", "Match the bag to the front.")
    drive(completed("character"))
    # Only the side and back are redone against the approved front.
    assert runtime.views() == ["r0-front", "r0-side", "r0-back", "r1-side", "r1-back"]
    brief = runtime.brief(1)
    assert list(brief["views"]) == ["side", "back"]
    assert [issue["view"] for issue in brief["imageReviewIssues"]] == ["side", "back"]
    front = runtime.plans[3]["references"][0]
    assert front["view"] == "front" and slot(front["uploadId"]) == "h-r0-front"
    task = task_of("character")
    report = task.output["imageProduction"]
    assert report["candidates"][0]["humanReview"]["decision"] == "redo"
    assert report["candidates"][1]["review"] == PASS and task.completion_reason == ""
    assert AssetVersion.objects.get().upload.slot == "r1-sheet"


def test_force_adopt_registers_the_blocked_candidate(settings, monkeypatch, tmp_path):
    runtime = AssetRuntime(settings, monkeypatch, tmp_path)
    runtime.schedule("prop", "aiReviewOverride")
    runtime.programmed_reviews[:] = [MANUAL]
    drive(lambda: pending().exists())
    review = pending().get()
    task = task_of("prop")
    candidate = ExecutionUpload.objects.get(pk=review.subject["uploadId"])
    assert (review.kind, review.round, candidate.slot) == ("image_review_override", 1, "r0-prop")
    assert review.subject == {"uploadId": str(candidate.pk), "assetKey": "fixture-prop"}
    assert review.context == {"title": "Test prop", "aiReview": MANUAL, "history": [], "previousComment": None}

    decide("force_adopt")
    drive(completed("prop"))
    task.refresh_from_db()
    assert task.completion_reason == "人工裁决采用"
    version = AssetVersion.objects.get()
    assert version.upload.slot == "r0-prop" and version.upload.execution_id == task.current_execution_id
    assert runtime.storage.objects[version.upload.object_key] == runtime.storage.objects[candidate.object_key]
    [adopted] = task.output["imageProduction"]["candidates"]
    assert adopted["review"] == MANUAL and adopted["uploadId"] == str(version.upload_id)
    assert adopted["carriedFrom"] == str(candidate.pk)
    assert adopted["humanReview"] == {"reviewId": str(review.pk), "round": 1, "decision": "force_adopt", "comment": ""}
    assert runtime.views() == ["r0-prop"]


def test_a_force_adoption_without_its_decided_review_is_refused():
    from production.completion import _check_force_adoption
    from scheduler.tasks import PlanError

    class Execution:
        task_id = uuid4()

    claimed = {"imageProduction": {"candidates": [{"humanReview": {"reviewId": str(uuid4()), "decision": "force_adopt"}}]}}
    with pytest.raises(PlanError):
        _check_force_adoption(Execution(), claimed)
    _check_force_adoption(Execution(), {"imageProduction": {"candidates": [{"review": PASS}]}})


@pytest.mark.parametrize(("reviews", "code"), [
    ([MANUAL], "image_review_needs_confirmation"),
    ([UNCITED, UNCITED], "image_review_unverified"),
])
def test_keep_blocked_fails_with_the_original_error_and_a_retry_starts_over(
    reviews, code, settings, monkeypatch, tmp_path,
):
    runtime = AssetRuntime(settings, monkeypatch, tmp_path)
    schedule = runtime.schedule("prop", "aiReviewOverride")
    runtime.programmed_reviews[:] = reviews
    drive(lambda: pending().exists())
    assert pending().get().context["aiReview"] == reviews[-1]
    decide("keep_blocked")
    drive(blocked("prop"))
    task = task_of("prop")
    assert task.current_execution.result["error_code"] == code
    assert not AssetVersion.objects.exists() and HumanReview.objects.get().decision == "keep_blocked"
    assert "workflowResume" not in task.checkpoint

    runtime.programmed_reviews[:] = [PASS]
    configured_scheduler().retry(schedule.pk, task.pk)
    drive(completed("prop"))
    assert runtime.views() == ["r0-prop", "r0-prop"] and HumanReview.objects.count() == 1
    task.refresh_from_db()
    assert task.completion_reason == "" and AssetVersion.objects.get().upload.execution_id == task.current_execution_id


def test_redo_reworks_in_the_writers_session_and_holds_again_when_still_blocked(settings, monkeypatch, tmp_path):
    runtime = AssetRuntime(settings, monkeypatch, tmp_path)
    runtime.schedule("prop", "aiReviewOverride")
    runtime.programmed_reviews[:] = [MANUAL, MANUAL, PASS]
    drive(lambda: pending().exists())
    first = pending().get()
    decide("redo", "Pointed nose.")
    drive(lambda: pending(round=2).exists())

    brief = runtime.brief(1)
    assert brief["imageReviewIssues"] == [{"view": "all", "source": "human_review", "comment": "Pointed nose."}]
    assert brief["repairCandidateViews"] == ["prop"]
    assert runtime.writer_requests[1]["sessionName"] == runtime.writer_requests[0]["sessionName"]
    [rejected] = runtime.plans[1]["references"]
    assert slot(rejected["uploadId"]) == "h-r0-prop"
    second = pending().get()
    assert slot(second.subject["uploadId"]) == "r1-prop"
    assert second.context["previousComment"] == "Pointed nose."
    assert second.context["history"] == [
        {"source": "image_review", "attempt": 0, "uploadId": first.subject["uploadId"],
         "decision": "manual", "issues": MANUAL["issues"]},
        {"source": "human", "kind": "image_review_override", "round": 1, "decision": "redo",
         "comment": "Pointed nose."},
    ]

    decide("redo", "Even more pointed.")
    drive(completed("prop"))
    assert runtime.views() == ["r0-prop", "r1-prop", "r1-prop"]
    task = task_of("prop")
    candidates = task.output["imageProduction"]["candidates"]
    assert [item.get("humanReview", {}).get("decision") for item in candidates] == ["redo", "redo", None]
    assert task.completion_reason == "" and AssetVersion.objects.get().upload.slot == "r1-prop"


def test_disabled_nodes_keep_the_existing_failure(settings, monkeypatch, tmp_path):
    runtime = AssetRuntime(settings, monkeypatch, tmp_path)
    runtime.schedule("prop", "characterFront")
    runtime.programmed_reviews[:] = [MANUAL]
    drive(blocked("prop"))
    assert task_of("prop").current_execution.result["error_code"] == "image_review_needs_confirmation"
    assert not HumanReview.objects.exists()


# 分镜图的 AI 成图审核阻塞裁决


class ShotRuntime(ShotImageRuntime):
    def __init__(self, settings, monkeypatch, tmp_path):
        super().__init__(settings, monkeypatch, tmp_path, foreign_version=False)
        self.design_keys = []

    def agent_request(self, method, url, *, params, json, headers, **options):
        if method == "POST" and json["stepVersion"] == "shot-design-v1":
            self.design_keys.append(json["stepKey"])
            # The fixture only answers first designs; a redo shares the same session and reply.
            json = {**json, "stepKey": "shot-design.0"}
        return super().agent_request(method, url, params=params, json=json, headers=headers, **options)


@pytest.mark.parametrize("decision", ["force_adopt", "redo"])
def test_blocked_shot_image_is_held_for_a_ruling(decision, settings, monkeypatch, tmp_path):
    settings.HUMAN_REVIEW = frozenset({"aiReviewOverride"})
    runtime = ShotRuntime(settings, monkeypatch, tmp_path)
    manual = {"decision": "manual", "issues": [{
        "view": "frame", "location": "Counter", "evidence": "The hand is hidden", "acceptance": "Show the hand.",
    }]}
    runtime.programmed_reviews[:] = [PASS, PASS, manual]
    project, _ = create_project(EPISODE_IDEA)
    runtime.scheduler.set_enabled(project.pk, True)
    drive_episode(runtime, lambda: pending().exists(), images=True)

    assert "humanReview" not in Task.objects.get(task_type="series_plan").input
    # Global assets and the episode's new assets both carry the frozen nodes.
    for kind in ("character", "scene"):
        assert Task.objects.get(task_type=f"{kind}_asset").input["humanReview"] == {
            "characterFront": False, "aiReviewOverride": True,
        }
    shot = Task.objects.get(task_type="shot_image")
    assert shot.input["humanReview"] == {"aiReviewOverride": True}
    dispatch = Dispatch.objects.get(execution=shot.current_execution, kind=DispatchKind.MANAGED)
    assert "humanReview" not in dispatch.payload["input"]
    review = pending().get()
    assert review.subject == {"uploadId": review.subject["uploadId"], "shotId": "production:e1:s1:design",
                              "episodeNumber": 1, "shotNumber": 1}
    assert slot(review.subject["uploadId"]) == "r0-frame-formatted"
    assert review.context == {"title": "第 1 集第 1 镜首帧", "aiReview": manual, "history": [],
                              "previousComment": None}

    runtime.programmed_reviews[:] = [PASS]
    decide(decision, "Show her hand on the counter." if decision == "redo" else "")
    drive_episode(runtime, lambda: AssetVersion.objects.filter(asset__kind="image").exists(), images=True)
    shot.refresh_from_db()
    adopted = AssetVersion.objects.get(asset__kind="image")
    assert adopted.upload.execution_id == shot.current_execution_id
    assert Shot.objects.get(episode__project=project, number=1).image["versionId"] == str(adopted.pk)
    if decision == "force_adopt":
        assert shot.completion_reason == "人工裁决采用" and adopted.upload.slot == "r0-frame-formatted"
        assert runtime.design_keys == ["shot-design.0"] and len(runtime.shot_plans) == 1
        return
    assert shot.completion_reason == "" and adopted.upload.slot == "r1-frame-formatted"
    assert runtime.design_keys == ["shot-design.0", "shot-design.1"]
    first, redo = runtime.direction_requests
    assert redo["sessionName"] == first["sessionName"] and redo["preserveTurns"] == [1]
    assert "Show her hand on the counter." in redo["prompt"]
    previous = runtime.shot_plans[1]["references"][-1]
    assert previous["view"] == "frame" and slot(previous["uploadId"]) == "h-r0-frame-formatted"
    assert shot.output["imageProduction"]["candidates"][0]["humanReview"]["decision"] == "redo"
