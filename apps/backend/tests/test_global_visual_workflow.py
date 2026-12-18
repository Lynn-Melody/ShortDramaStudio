import json
from base64 import b64decode, b64encode
from contextlib import nullcontext
from io import BytesIO
from uuid import uuid4

import httpx
import pytest
from botocore.exceptions import ClientError
from django.utils import timezone
from PIL import Image
from rest_framework.test import APIClient

from media.models import AssetVersion, ExecutionUpload
from media.workflow_outputs import prepare_workflow_outputs
from production.global_visual_workflow import (
    _checkpoint_without_unverifiable_checks, _validate_art_prompt_views, scoped_recheck_issues, unverifiable_check,
    without_unverifiable_checks,
)
from production.models import Project
from production.seedream import SEEDREAM_MODEL, SEEDREAM_URL
from production.tasks import GlobalAssets
from scheduler.models import Dispatch, DispatchKind, ExecutionState, Task, TaskState
from scheduler.service import PROVIDER_CHECK
from scheduler.worker import Worker, configured_scheduler
from studio.agent_workflows import advance_workflow


class Objects:
    def __init__(self):
        self.objects = {}

    def close(self):
        pass

    def put_object(self, Bucket, Key, Body, ContentType, **options):
        if Key in self.objects:
            raise ClientError({"ResponseMetadata": {"HTTPStatusCode": 412}}, "PutObject")
        self.objects[Key] = (Body, ContentType)

    def head_object(self, Bucket, Key):
        value, mime = self.objects[Key]
        return {"ContentLength": len(value), "ContentType": mime, "ETag": f'"{len(value)}"'}

    def get_object(self, Bucket, Key):
        value, mime = self.objects[Key]
        return {"ContentType": mime, "Body": BytesIO(value)}


class Runtime:
    def __init__(self, settings, monkeypatch, tmp_path):
        self.media_jobs = {}
        self.prompt_agents = {key: str(uuid4()) for key in ("writer", "reviewer")}
        self.storage = Objects()
        settings.STUDIO_MEDIA_BUCKET = "test-media"
        settings.AGENT_SERVICE_URL = "http://agents:8010"
        settings.AGENT_RUN_TOKEN = "test-agent-runtime"
        settings.AGENT_PLATFORM_TOKEN = "test-agent-platform"
        settings.IMAGE_MEDIA_URL = "http://media:8021"
        settings.IMAGE_MEDIA_TOKEN = "test-image-media"
        self.api = APIClient()
        self.api.credentials(HTTP_AUTHORIZATION="Bearer test-agent-platform")
        self.generation_calls = []
        self.generation_inputs = []
        self.fail_first_generation = True
        self.pending_first_generation = False
        self.programmed_reviews = []
        self.audits = []
        self.review_inputs = []
        self.review_versions = []
        self.runs = {}
        self.scheduler = configured_scheduler()
        monkeypatch.setattr("production.global_visual_workflow.storage_client", lambda: self.storage)
        monkeypatch.setattr("media.workflow_outputs.storage_client", lambda: self.storage)
        monkeypatch.setattr("media.uploads.sign_upload", self.sign_upload)
        monkeypatch.setattr("studio.agent_platform_views.sign_preview", self.sign_preview)
        monkeypatch.setattr(httpx, "request", self.agent_request)
        monkeypatch.setattr(httpx, "post", self.media_request)

    @staticmethod
    def sign_upload(upload, deadline):
        return f"http://objects:9000/{upload.object_key}", {"Content-Type": upload.content_type}, deadline

    @staticmethod
    def sign_preview(upload, *, deadline_at):
        return f"http://objects:9000/{upload.object_key}", deadline_at

    def media_request(self, url, *, json, headers, **options):
        assert headers["Authorization"] == "Bearer test-image-media" and not options["trust_env"]
        if url.endswith("/generate"):
            plan = json["plan"]
            self.generation_calls.append((plan["viewStep"], headers["Idempotency-Key"]))
            self.generation_inputs.append(json["input"])
            for reference in plan["references"]:
                with Image.open(BytesIO(b64decode(reference["base64"]))) as image:
                    assert image.size == (24, 32)
                    assert reference["view"] in ("front", "overview", plan["view"])
            result = self.generate(plan, headers["Idempotency-Key"])
            if self.fail_first_generation:
                self.fail_first_generation = False
                raise httpx.ReadTimeout("The media fixture accepted the request before losing its response")
            if self.pending_first_generation:
                self.pending_first_generation = False
                return httpx.Response(202, json={"status": "pending", "jobId": result["jobId"]})
            return httpx.Response(200, json=result)
        [grant] = json["grants"]
        key = grant["url"].split("/", 3)[-1]
        artifact = self.media_jobs[json["jobId"]]
        self.storage.objects.setdefault(key, (artifact, grant["headers"]["Content-Type"]))
        return httpx.Response(200, json={"uploaded": True})

    def generate(self, plan, key):
        pixels = {"front": (192, 0, 0), "side": (0, 192, 0), "back": (0, 0, 192)}
        raw = BytesIO()
        Image.new("RGB", (24, 32), pixels.get(plan["view"], "purple")).save(raw, format="PNG")
        artifact = self.media_jobs.setdefault(key, raw.getvalue())
        assert artifact == raw.getvalue()
        return {"status": "succeeded", "jobId": key,
                "files": [{"slot": "main", "sizeBytes": len(artifact), "contentType": "image/png"}]}

    def agent_request(self, method, url, *, params, json, headers, **options):
        assert headers["Authorization"] == "Bearer test-agent-runtime"
        if method == "GET":
            return httpx.Response(200, json=self.runs[url.rsplit("/", 1)[-1]])
        identity = {key: json[key] for key in ("projectId", "taskId", "schemaVersion", "executionId")}
        path = f"/internal/v1/executions/{identity['executionId']}"
        scope = {key: value for key, value in identity.items() if key != "executionId"}
        response = self.api.get(path + "/agent-context", scope)
        assert response.status_code == 200 and response.json()["active"]
        fixed_input = response.json()["fixedInput"]
        if json["role"] in ("art_director", "image_prompt_reviewer", "image_producer"):
            result = PASS
            if json["role"] == "art_director":
                from json import loads
                views = loads(json["prompt"].split("\n", 1)[1])["views"]
                result = {"views": [
                    {"view": view, "baseView": {"side": "front", "back": "front", "reverse": "overview"}.get(view, "none"),
                     "checks": [], "prompt": f"{fixed_input['visualGuide']} {fixed_input['asset']['description']} {text}"}
                    for view, text in views.items()
                ]}
            elif json["role"] == "image_producer":
                assert json["agentId"] == fixed_input["imageProductionAgentId"]
                result = {"outcome": "consistent", "findings": []}
            run = {
                "id": str(uuid4()), "agentId": json["agentId"], "sessionId": str(uuid4()), "turnId": str(uuid4()),
                "turnNo": 1, "status": "succeeded", "deadlineAt": json["deadlineAt"], "error": None,
                "result": {"schemaVersion": json["stepVersion"], "data": result},
            }
            self.runs[run["id"]] = run
            return httpx.Response(202, json=run)
        if "imageReviewChecks" not in fixed_input:
            assert fixed_input["visualGuide"] == "warm interiors"
        self.review_inputs.append((json["agentId"], fixed_input))
        self.review_versions.append(json["stepVersion"])
        candidate = fixed_input["candidateUploadId"]
        grant = self.api.post(path + "/agent-input-reads", {**identity, "uploadId": candidate}, format="json")
        assert grant.status_code == 200
        upload = ExecutionUpload.objects.get(pk=candidate)
        view_uploads = fixed_input.get("imageReviewViewUploads", [])
        for item in view_uploads:
            view_grant = self.api.post(path + "/agent-input-reads", {**identity, "uploadId": item["uploadId"]},
                                       format="json")
            assert view_grant.status_code == 200 and view_grant.json()["uploadId"] == item["uploadId"]
            assert ExecutionUpload.objects.get(pk=item["uploadId"]).slot.endswith("-" + item["view"])
        permitted = {candidate, *(item["uploadId"] for item in view_uploads)}
        stray = ExecutionUpload.objects.filter(execution=upload.execution).exclude(pk__in=permitted).first()
        if stray:
            denied = self.api.post(path + "/agent-input-reads", {**identity, "uploadId": str(stray.pk)}, format="json")
            assert denied.status_code == 404
        raw, mime = self.storage.objects[grant.json()["url"].split("/", 3)[-1]]
        assert mime in ("image/png", "image/jpeg")
        with Image.open(BytesIO(raw)) as image:
            self.audits.append((candidate, image.size, [image.getpixel((x, 0)) for x in range(0, image.width, 24)]))
        run = {
            "id": str(uuid4()), "agentId": json["agentId"], "sessionId": str(uuid4()), "turnId": str(uuid4()),
            "turnNo": 1, "status": "succeeded", "deadlineAt": json["deadlineAt"], "error": None,
            "result": {"schemaVersion": json["stepVersion"], "data": self.programmed_reviews.pop(0)},
        }
        self.runs[run["id"]] = run
        return httpx.Response(202, json=run)

    def schedule(self, kind, *, extra=None):
        asset = {"assetKey": f"fixture-{kind}", "kind": kind, "title": f"Test {kind}",
                 "description": "A fixed design requirement", **(extra or {})}
        inputs = {"assets": [asset], "visualGuide": "warm interiors",
                  "assetPromptAgents": self.prompt_agents, "imageProduction": {"agent": str(uuid4())}}
        schedule, _ = self.scheduler.create_schedule(GlobalAssets, inputs)
        Project.objects.create(schedule=schedule, idea="Image review test")
        self.scheduler.set_enabled(schedule.pk, True)
        return schedule

    def drive(self, final_state, *, task_type):
        for _ in range(60):
            task = Task.objects.filter(task_type=task_type).first()
            if task and task.current_execution and task.current_execution.state == final_state:
                return task
            Dispatch.objects.filter(kind=DispatchKind.MANAGED, delivered_at__isnull=True).update(
                available_at=timezone.now(),
            )
            worker = Worker(configured_scheduler(), advance_workflow=advance_workflow,
                            managed_prepare_outputs=prepare_workflow_outputs)
            worker.tick()
        pytest.fail("Global asset did not reach its expected state")


PASS = {"decision": "pass", "issues": []}
SIDE_ISSUE = {"view": "side", "location": "Bag", "evidence": "Wrong side", "acceptance": "Same side as the front"}


@pytest.mark.django_db(transaction=True)
def test_character_review_checks_actual_ordered_sheet_and_adopts_only_revision(settings, monkeypatch, tmp_path):
    runtime = Runtime(settings, monkeypatch, tmp_path)
    runtime.schedule("character")
    runtime.programmed_reviews[:] = [{"decision": "revise", "issues": [{**SIDE_ISSUE, "criterion": "结构崩坏"}]}, PASS]
    task = runtime.drive(ExecutionState.SUCCEEDED, task_type="character_asset")
    assert task.state == TaskState.COMPLETED
    assert [key for key, _ in runtime.generation_calls] == ["r0-front", "r0-front", "r0-side", "r0-back", "r1-side"]
    for _, review_input in runtime.review_inputs:
        assert set(review_input["imageReviewViews"]) == {"front", "side", "back", "all"}
    first_views, second_views = (
        [(item["view"], ExecutionUpload.objects.get(pk=item["uploadId"]).slot)
         for item in review_input["imageReviewViewUploads"]]
        for _, review_input in runtime.review_inputs
    )
    assert first_views == [("front", "r0-front"), ("side", "r0-side"), ("back", "r0-back")]
    assert second_views == [("front", "r0-front"), ("side", "r1-side"), ("back", "r0-back")]
    assert runtime.generation_calls[0] == runtime.generation_calls[1]
    first, second = runtime.audits
    expected_panels = [(192, 0, 0), (0, 192, 0), (0, 0, 192)]
    assert first[1:] == second[1:] == ((72, 32), expected_panels)
    version = AssetVersion.objects.get()
    assert str(version.upload_id) == second[0] != first[0]
    assert task.output["asset"]["versionId"] == str(version.pk)


@pytest.mark.django_db(transaction=True)
def test_scene_review_needs_confirmation_without_adopting_either_view(settings, monkeypatch, tmp_path):
    runtime = Runtime(settings, monkeypatch, tmp_path)
    runtime.schedule("scene", extra={"reverseViewPrompt": "See the back of the station."})
    runtime.programmed_reviews[:] = [{"decision": "manual", "issues": [{**SIDE_ISSUE, "view": "reverse"}]}]
    task = runtime.drive(ExecutionState.FAILED, task_type="scene_asset")
    assert [key for key, _ in runtime.generation_calls] == ["r0-overview", "r0-overview", "r0-reverse"]
    assert runtime.audits[0][1] == (48, 32)
    assert runtime.review_inputs[0][1]["imageReviewViews"] == ["overview", "reverse", "all"]
    assert [item["view"] for item in runtime.review_inputs[0][1]["imageReviewViewUploads"]] == ["overview", "reverse"]
    assert task.current_execution.result["error_code"] == "image_review_needs_confirmation"
    assert not AssetVersion.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_missing_image_provider_blocks_before_generation(settings, monkeypatch, tmp_path):
    runtime = Runtime(settings, monkeypatch, tmp_path)
    runtime.schedule("prop")
    settings.IMAGE_MEDIA_URL = ""
    task = runtime.drive(ExecutionState.FAILED, task_type="prop_asset")
    assert task.current_execution.result["error_code"] == "image_media_unconfigured"
    assert not runtime.generation_calls and not runtime.runs


@pytest.mark.django_db(transaction=True)
def test_prop_reuses_the_pending_generation_and_adopts_actual_candidate(settings, monkeypatch, tmp_path):
    runtime = Runtime(settings, monkeypatch, tmp_path)
    runtime.fail_first_generation = False
    runtime.pending_first_generation = True
    runtime.schedule("prop")
    runtime.programmed_reviews[:] = [PASS]
    task = runtime.drive(ExecutionState.SUCCEEDED, task_type="prop_asset")
    assert task.state == TaskState.COMPLETED
    first, second = runtime.generation_calls
    assert first == second and first[0] == "r0-prop"
    assert str(AssetVersion.objects.get().upload_id) == runtime.audits[0][0]


@pytest.mark.django_db(transaction=True)
def test_seedream_character_reuses_stored_view_after_lost_upload_response(settings, monkeypatch, tmp_path):
    runtime = Runtime(settings, monkeypatch, tmp_path)
    settings.SEEDREAM_IMAGES = True
    settings.SEEDREAM_API_KEY = "test-shared-ark-key"
    runtime.schedule("character")
    runtime.programmed_reviews[:] = [PASS]
    image = BytesIO()
    Image.new("RGB", (24, 32), "red").save(image, format="JPEG")
    encoded = b64encode(image.getvalue()).decode()
    requests = []

    def ark(method, url, *, json, headers, **options):
        assert method == "POST" and url == SEEDREAM_URL
        assert headers["Authorization"] == "Bearer test-shared-ark-key" and not options["trust_env"]
        assert options["timeout"].connect == 5
        assert options["timeout"].read == 90
        assert json["model"] == SEEDREAM_MODEL and json["response_format"] == "b64_json"
        assert json["output_format"] == "jpeg" and not json["watermark"]
        assert "A fixed design requirement" in json["prompt"] and "warm interiors" in json["prompt"]
        requests.append((json, headers["X-Client-Request-Id"]))
        return nullcontext(httpx.Response(200, json={"data": [{"b64_json": encoded}]}))

    store = runtime.storage.put_object

    def lose_first_upload_response(**kwargs):
        store(**kwargs)
        if len(runtime.storage.objects) == 1:
            raise ClientError({"ResponseMetadata": {"HTTPStatusCode": 500}}, "PutObject")

    monkeypatch.setattr(httpx, "stream", ark)
    monkeypatch.setattr(runtime.storage, "put_object", lose_first_upload_response)
    task = runtime.drive(ExecutionState.SUCCEEDED, task_type="character_asset")

    (front, front_id), (side, side_id), (back, back_id) = requests
    assert "image" not in front and "正面" in front["prompt"]
    assert "侧面" in side["prompt"] and "背面" in back["prompt"]
    assert side["image"] == back["image"] == [f"data:image/jpeg;base64,{encoded}"]
    assert not runtime.generation_calls
    jobs = task.current_execution.provider_jobs
    assert {step: job["job_id"] for step, job in jobs.items()} == {
        "r0-front": front_id, "r0-side": side_id, "r0-back": back_id,
    }
    assert AssetVersion.objects.get().upload_id == task.current_execution.uploads.get(slot="r0-sheet").pk


@pytest.mark.django_db(transaction=True)
def test_seedream_lost_response_requires_provider_check_before_retry(settings, monkeypatch, tmp_path):
    runtime = Runtime(settings, monkeypatch, tmp_path)
    settings.SEEDREAM_IMAGES = True
    settings.SEEDREAM_API_KEY = "test-shared-ark-key"
    runtime.schedule("prop")
    requests = []

    def lost_response(method, url, **kwargs):
        requests.append(url)
        raise httpx.ReadTimeout("Ark did not return the image")

    monkeypatch.setattr(httpx, "stream", lost_response)
    task = runtime.drive(ExecutionState.FAILED, task_type="prop_asset")
    assert task.current_execution.result["error_code"] == "seedream_submit_unknown"
    assert task.blocked_reason == PROVIDER_CHECK
    assert task.current_execution.provider_jobs["r0-prop"]["provider"] == "seedream"
    assert requests == [SEEDREAM_URL]
    assert not AssetVersion.objects.exists()


class PromptReviewRuntime(Runtime):
    def __init__(self, settings, monkeypatch, tmp_path):
        super().__init__(settings, monkeypatch, tmp_path)
        settings.SEEDREAM_IMAGES = True
        settings.SEEDREAM_API_KEY = "fixture"
        self.prompt_agents = {key: str(uuid4()) for key in ("writer", "reviewer")}
        self.prompt_results = []
        self.events = []
        self.prompt_requests = []
        self.prompt_contexts = []
        self.writer_sessions = []
        self.sizes = []
        self.reviewer_sessions = []
        buffer = BytesIO()
        Image.new("RGB", (24, 32), "red").save(buffer, format="JPEG")
        sample = b64encode(buffer.getvalue()).decode()

        def ark(method, url, *, json, **options):
            assert method == "POST" and url == SEEDREAM_URL
            self.events.append(("seedream", json["prompt"], "image" in json))
            self.sizes.append(json["size"])
            return nullcontext(httpx.Response(200, json={"data": [{"b64_json": sample}]}))

        monkeypatch.setattr(httpx, "stream", ark)

    def agent_request(self, method, url, *, params, json, headers, **options):
        if method == "GET" or json["role"] in ("image_reviewer", "image_producer"):
            return super().agent_request(method, url, params=params, json=json, headers=headers, **options)
        role = "writer" if json["role"] == "art_director" else "reviewer"
        assert json["agentId"] == self.prompt_agents[role]
        expected = "art-asset-prompt-v1" if role == "writer" else "asset-prompt-review-v2"
        assert json["stepVersion"] == expected
        identity = {key: json[key] for key in ("projectId", "taskId", "schemaVersion")}
        path = f"/internal/v1/executions/{json['executionId']}/agent-context"
        context = self.api.get(path, identity).json()["fixedInput"]
        assert context["idea"] == "Image review test" and "candidateUploadId" not in context
        if role == "writer":
            self.writer_sessions.append(json["sessionName"])
        else:
            self.reviewer_sessions.append(json["sessionName"])
        self.events.append((role, json["stepKey"]))
        self.prompt_requests.append(json["prompt"])
        self.prompt_contexts.append(context)
        result = self.prompt_results.pop(0)
        if "views" in result:
            for item in result["views"]:
                item.setdefault("baseView", {"side": "front", "back": "front", "reverse": "overview"}.get(item["view"], "none"))
        run = {
            "id": str(uuid4()), "agentId": json["agentId"], "sessionId": str(uuid4()), "turnId": str(uuid4()),
            "turnNo": 1, "status": "succeeded", "deadlineAt": json["deadlineAt"], "error": None,
            "result": {"schemaVersion": expected, "data": result},
        }
        if "error" in result:
            run.update(status="failed", error=result["error"], result=None)
        self.runs[run["id"]] = run
        return httpx.Response(202, json=run)


def draft(prompt, check="A matte switch is visible.", *, view="overview"):
    return {"views": [{"view": view, "prompt": prompt, "checks": [check], "baseView": "none"}]}


def prompt_issue(quote, change, *, view="overview"):
    return {"view": view, "quote": quote, "change": change}


@pytest.mark.django_db(transaction=True)
def test_seedream_waits_for_prompt_approval_and_rechecks_the_image_revision(settings, monkeypatch, tmp_path):
    runtime = PromptReviewRuntime(settings, monkeypatch, tmp_path)
    runtime.schedule("scene")
    detailed_review = ("Keep the shelter empty. " + "Specify which static details need to remain recognizable. " * 5).strip()
    assert 240 < len(detailed_review) <= 600
    combined = prompt_issue('"first proposal...matte switch is visible"', "Keep the visible switch.")
    stale = prompt_issue("first proposal…absent centimetres", "Do not carry this stale note into the writer session.")
    reversed_quote = prompt_issue("matte switch is visible…first proposal", "Reject the reversed excerpts.")
    repair_prompt = "The switch is visible and lit. " + "The light is reflected on each nearby window. " * 7
    repair_prompt = repair_prompt.strip()
    assert 240 < len(repair_prompt) <= 2000
    first_repair_issue = prompt_issue(repair_prompt, "Make the switch visible and unlit.")
    second_repair_issue = prompt_issue("switch is hidden", "Show the unlit switch in the frame.")
    runtime.prompt_results[:] = [
        draft("Unapproved first proposal."),
        {"decision": "revise", "issues": [prompt_issue('"first proposal"', detailed_review), combined, stale, reversed_quote]},
        draft("Approved empty shelter."), PASS,
        draft(repair_prompt), {"decision": "revise", "issues": [first_repair_issue]},
        draft("The switch is hidden."), {"decision": "revise", "issues": [second_repair_issue]},
        draft("Approved repair of the shelter."), PASS,
    ]
    issue = {**SIDE_ISSUE, "view": "overview", "criterion": "A matte switch is visible.",
             "acceptance": "Keep the switch unlit."}
    runtime.programmed_reviews[:] = [{"decision": "revise", "issues": [issue]}, PASS]
    task = runtime.drive(ExecutionState.SUCCEEDED, task_type="scene_asset")

    assert task.state == TaskState.COMPLETED
    assert [event[0] for event in runtime.events] == [
        "writer", "reviewer", "writer", "reviewer", "seedream",
        "writer", "reviewer", "writer", "reviewer", "writer", "reviewer", "seedream",
    ]
    assert [event[1:] for event in runtime.events if event[0] == "seedream"] == [
        ("Approved empty shelter.", False), ("Approved repair of the shelter.", True),
    ]
    assert detailed_review in runtime.prompt_requests[2]
    assert combined["change"] in runtime.prompt_requests[2]
    assert stale["change"] not in runtime.prompt_requests[2]
    assert reversed_quote["change"] not in runtime.prompt_requests[2]
    assert runtime.writer_sessions == [f"{task.pk}/art_director"] * 5
    assert runtime.reviewer_sessions == [f"{task.pk}/asset-prompt-reviewer"] * 5
    first_recheck = json.loads(runtime.prompt_requests[3].split("\n", 1)[1])
    assert [item["change"] for item in first_recheck["previousPromptReviewIssues"]] == [detailed_review, combined["change"]]
    assert all("visualGuide" in context and "description" in context["asset"] for context in runtime.prompt_contexts)
    assert "Keep the switch unlit." in runtime.prompt_requests[4]
    assert "成图反馈都不能新增必验项" in runtime.prompt_requests[5]
    assert first_repair_issue["change"] in runtime.prompt_requests[6]
    assert second_repair_issue["change"] in runtime.prompt_requests[8]
    last_reviewer_prompt, last_reviewer_input = runtime.prompt_requests[9].split("\n", 1)
    assert "接受能生成同一画面效果的等义表达" in last_reviewer_prompt
    assert json.loads(last_reviewer_input) == {
        "draft": draft("Approved repair of the shelter."),
        "views": ["overview"],
        "imageReviewIssues": [issue],
        "previousPromptReviewIssues": [second_repair_issue],
    }
    for (_, context), check in zip(
        runtime.review_inputs, ("A matte switch is visible.", "A matte switch is visible."), strict=True,
    ):
        assert "visualGuide" not in context and "description" not in context["asset"]
        assert context["imageReviewChecks"] == {"overview": [check]}
    assert AssetVersion.objects.get().upload.slot == "r1-overview"


@pytest.mark.django_db(transaction=True)
def test_image_repair_prompt_revision_limit_keeps_unapproved_image_out(settings, monkeypatch, tmp_path):
    runtime = PromptReviewRuntime(settings, monkeypatch, tmp_path)
    runtime.schedule("prop")
    runtime.prompt_results[:] = [draft("Approved plane.", view="prop"), PASS]
    for attempt in range(3):
        prompt = f"Plane with rounded nose, draft {attempt}."
        runtime.prompt_results.extend([
            draft(prompt, view="prop"),
            {"decision": "revise", "issues": [prompt_issue(prompt, "Show the pointed nose.", view="prop")]},
        ])
    runtime.programmed_reviews[:] = [{"decision": "revise", "issues": [
        {**SIDE_ISSUE, "view": "prop", "criterion": "A matte switch is visible."},
    ]}]
    task = runtime.drive(ExecutionState.FAILED, task_type="prop_asset")

    assert task.current_execution.result["error_code"] == "asset_prompt_review_blocked"
    assert [event for event in runtime.events if event[0] == "seedream"] == [("seedream", "Approved plane.", False)]
    assert list(task.current_execution.uploads.values_list("slot", flat=True)) == ["r0-prop"]
    assert not AssetVersion.objects.exists()
    assert runtime.prompt_results == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(("kind", "views", "has_reference"), [
    ("character", ["front", "side", "back"], [False, True, True]),
    ("prop", ["prop"], [False]),
])
def test_prompt_review_groups_all_views_of_an_asset(kind, views, has_reference, settings, monkeypatch, tmp_path):
    runtime = PromptReviewRuntime(settings, monkeypatch, tmp_path)
    runtime.schedule(kind)
    prompts = [f"Approved {view}." for view in views]
    runtime.prompt_results[:] = [{"views": [
        {"view": view, "prompt": prompt, "checks": [f"Usable {view} view."]}
        for view, prompt in zip(views, prompts, strict=True)
    ]}, PASS]
    runtime.programmed_reviews[:] = [PASS]
    runtime.drive(ExecutionState.SUCCEEDED, task_type=f"{kind}_asset")

    assert [event[0] for event in runtime.events[:2]] == ["writer", "reviewer"]
    assert runtime.events[2:] == [
        ("seedream", prompt, reference) for prompt, reference in zip(prompts, has_reference, strict=True)
    ]
    assert runtime.sizes == (["1584x2816"] * 3 if kind == "character" else ["2K"])
    [(_, fixed)] = runtime.review_inputs
    assert set(fixed["imageReviewChecks"]) == set(views)
    assert fixed["imageReviewPrompts"] == dict(zip(views, prompts, strict=True))
    assert [item["view"] for item in fixed.get("imageReviewViewUploads", [])] == (views if len(views) > 1 else [])


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(("results", "code"), [
    ([draft("Wrong view.", view="front")], "invalid_asset_prompt"),
    ([draft("Input conflict."),
      {"decision": "upstream_conflict", "issues": [prompt_issue("Input conflict", "Edit the visual plan.")]},
      draft("Still conflicting."),
      {"decision": "upstream_conflict", "issues": [prompt_issue("Still conflicting", "Edit the visual plan.")]},
      draft("Conflict persists."),
      {"decision": "upstream_conflict", "issues": [prompt_issue("Conflict persists", "Edit the visual plan.")]}],
     "asset_prompt_upstream_conflict"),
    ([draft("Draft."), {"error": {"code": "invalid_model_output", "detail": "Invalid output."}}],
     "asset_prompt_reviewer_failed"),
    ([draft("Draft."), {"decision": "revise", "issues": [prompt_issue("Draft", "Fix it.")]},
      draft("Edited."), {"decision": "revise", "issues": [prompt_issue("Edited", "Still needs work.")]},
      draft("Edited again."), {"decision": "revise", "issues": [prompt_issue("Edited again", "Still needs work.")]}],
     "asset_prompt_review_blocked"),
    ([draft("A paper plane with a pointed nose."),
      {"decision": "revise", "issues": [prompt_issue("12cm", "Remove the wingspan.")]}],
     "unverified_asset_prompt_review"),
])
def test_declined_asset_prompt_does_not_submit_an_image(results, code, settings, monkeypatch, tmp_path):
    runtime = PromptReviewRuntime(settings, monkeypatch, tmp_path)
    runtime.schedule("scene")
    runtime.prompt_results[:] = results
    task = runtime.drive(ExecutionState.FAILED, task_type="scene_asset")
    assert task.current_execution.result["error_code"] == code
    if code == "asset_prompt_reviewer_failed":
        assert "Invalid output." in task.current_execution.result["message"]
    assert all(event[0] != "seedream" for event in runtime.events)
    assert not task.current_execution.uploads.exists()


@pytest.mark.django_db(transaction=True)
def test_upstream_conflict_is_settled_by_the_idea_in_the_same_execution(settings, monkeypatch, tmp_path):
    runtime = PromptReviewRuntime(settings, monkeypatch, tmp_path)
    runtime.schedule("prop")
    conflict = prompt_issue("red paper", "The Idea asks for a yellow plane.", view="prop")
    runtime.prompt_results[:] = [
        draft("A plane folded from red paper.", view="prop"), {"decision": "upstream_conflict", "issues": [conflict]},
        draft("A plane folded from yellow paper.", view="prop"), PASS,
    ]
    runtime.programmed_reviews[:] = [PASS]
    task = runtime.drive(ExecutionState.SUCCEEDED, task_type="prop_asset")

    assert task.state == TaskState.COMPLETED
    revision_prompt, revision_brief = runtime.prompt_requests[2].split("\n", 1)
    brief = json.loads(revision_brief)
    assert "以原始 Idea 为准改写该特征" in brief["upstreamConflict"] and brief["promptReviewIssues"] == [conflict]
    assert "不要因为它与美术规划不同再次返回 upstream_conflict" in runtime.prompt_requests[3]
    assert [event[1] for event in runtime.events if event[0] == "seedream"] == ["A plane folded from yellow paper."]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(("criterion", "repaired"), [
    ("Usable prop view.", True),
    ("“Usable prop view.”", True),
    ("结构崩坏", True),
    ("画风不符", True),
    ("The paper must have no creases at all.", False),
])
def test_image_review_issues_must_cite_an_approved_check(criterion, repaired, settings, monkeypatch, tmp_path):
    runtime = PromptReviewRuntime(settings, monkeypatch, tmp_path)
    runtime.schedule("prop")
    runtime.prompt_results[:] = [draft("Approved plane.", "Usable prop view.", view="prop"), PASS]
    issue = {**SIDE_ISSUE, "view": "prop", "criterion": criterion}
    runtime.programmed_reviews[:] = [{"decision": "revise", "issues": [issue]}]
    if repaired:
        runtime.prompt_results.extend([draft("Repaired plane.", "Usable prop view.", view="prop"), PASS])
    runtime.programmed_reviews.append(PASS)
    task = runtime.drive(ExecutionState.SUCCEEDED, task_type="prop_asset")

    assert runtime.review_versions == ["global-image-review-v2"] * 2
    seedream = [event[1] for event in runtime.events if event[0] == "seedream"]
    assert seedream == (["Approved plane.", "Repaired plane."] if repaired else ["Approved plane."])
    assert AssetVersion.objects.get().upload.slot == ("r1-prop" if repaired else "r0-prop")
    assert task.state == TaskState.COMPLETED and runtime.prompt_results == []


@pytest.mark.parametrize(("check", "idea", "dropped"), [
    ("左颊痣距鼻翼1.2cm", "林晚左颊有颗痣。", True),
    ("左颊痣距鼻翼1.2 cm", "痣距鼻翼 1.2cm，是辨认关键。", False),
    ("左肩高于右肩1mm", "", True),
    ("正面站姿双脚微外八5°", "", True),
    ("睡袍主色为Pantone 19-4025灰蓝", "灰蓝睡袍", True),
    ("睡袍主色为 PANTONE 19-4025 灰蓝", "睡袍用 Pantone 19-4025。", False),
    ("边缘暗角衰减至70%透明度", "", True),
    ("灯光色温约2700K", "", True),
    ("钥匙柄颜色为#A0B1C2", "", True),
    ("左无名指银戒内圈刻‘LW·2021’", "她戴着一枚银戒。", True),
    # Engraved text is never legible at reference scale, so engraving checks go even when the Idea names them.
    ("银戒内圈刻字清晰", "戒指内圈刻着两人的名字。", True),
    ("戒指内圈刻着平安", "她的戒指内圈刻着平安。", True),
    ("左颊有浅褐色小痣，靠近鼻翼", "", False),
    ("碎裂后保留5片主碴", "", False),
    ("此刻门缝透出暖光", "", False),
    ("此刻有暖光从门缝透出", "门缝透出暖光", False),
    ("Usable prop view.", "", False),
    # Values are compared whole, so a different number never borrows an Idea value as a substring.
    ("钥匙齿长2mm", "钥匙长度12mm", True),
    ("边缘透明度0%", "透明度为70%", True),
    ("痣距鼻翼2cm", "痣距鼻翼1.2cm", True),
    ("痣距鼻翼1.2厘米", "痣距鼻翼1.2cm", False),
    ("人物身高1.75米", "衣服采用灰蓝色", True),
    ("门框宽高比为2:3", "门为深色", True),
    ("门框宽高比为2：3", "门框比例2:3", False),
    ("灯光色温偏暖", "灯光柔和偏暖", False),
    ("戒指内圈刻着“LW·2021”", "戒指内圈刻着“AB”", True),
    ("银戒内圈刻字“2021”", "铜牌刻有姓名", True),
    ("戒指内圈刻着“LW·2021”", "她的戒指内圈刻着“LW·2021”。", True),
    ("银戒内圈刻字2021", "铜牌刻有姓名", True),
    ("墙面色号为1234", "墙面为灰蓝色", True),
    ("墙面色号为5678", "墙面色号为1234", True),
    ("墙面色号：1234", "墙面色号为1234", False),
    ("零件长度1.234562mm", "零件长度1.234561mm", True),
    ("零件长度1.20mm", "零件长度1.2mm", False),
    ("灯光亮度100%", "灯光亮度100%", False),
    ("银戒内圈刻字“2021”", "故事发生在2021年，一枚银戒", True),
    ("戒指内圈刻着“AB”", "戒指内圈刻着“ABCD”", True),
    ("戒指内圈刻着AB", "戒指内圈刻着ABCD", True),
    ("戒指内圈刻着幸福", "戒指内圈刻着平安", True),
    ("量杯刻度清晰可见", "", False),
    ("她刻意避开猫眼", "", False),
    ("墙面色号为RAL 2000", "墙面色号为RAL 1000", True),
    ("墙面色号为Pantone 300", "墙面色号为Pantone 186", True),
    ("墙面颜色编号为RAL 2000", "墙面颜色编号为RAL 1000", True),
    ("墙面色号为RAL 1000", "墙面色号为 RAL 1000", False),
    ("零件长度1.2345678901234567890123456789012mm", "零件长度1.2345678901234567890123456789011mm", True),
    ("零件长度007mm", "零件长度7mm", False),
    ("戒指内圈刻着平安", "戒指内圈刻着平安喜乐", True),
    ("戒指内圈刻着幸福", "戒指内圈刻着幸福美满", True),
    ("银戒内圈刻着“平安，幸福”", "银戒内圈刻着“平安，喜乐”", True),
    ("银戒内圈刻着“A,C”", "银戒内圈刻着“A,B”", True),
    ("银戒内圈刻着‘平安，喜乐’", "银戒内圈刻着“平安，喜乐”。", True),
    ("戒指内圈刻着福", "戒指内圈刻着有福", True),
    ("银戒内圈刻着“ab”", "银戒内圈刻着“AB”", True),
    ("雕刻着花纹的门牌", "门牌雕刻着花纹", True),
    ("墙面色号为RAL-2000", "墙面色号为RAL-1000", True),
    ("墙面色号为RAL-2000", "墙面为米白色", True),
    ("墙面色号为RAL-1000", "墙面色号为RAL 1000", False),
    ("墙面颜色为RAL 1000", "墙面色号为RAL-1000", False),
    ("睡袍色号为Pantone 19-4025", "睡袍为Pantone 19-4025灰蓝", False),
    # Colour codes, sizes and colour temperatures never stand in for each other.
    ("墙面色号为2700K", "灯光色温为2700K", True),
    ("灯光色温为2700K", "墙面色号为2700K", True),
    ("墙面色号为120CM", "门框宽度为120cm", True),
    # Whitespace never hides an engraving.
    ("银戒内圈 刻平安", "她戴着一枚银戒", True),
    ("铜牌刻 有姓名", "铜牌表面光滑", True),
    ("银戒刻\n着平安", "银戒表面光滑", True),
    ("铜牌一 刻有姓名", "两块铜牌", True),
    ("银戒一\n刻着平安", "两枚银戒", True),
    ("铜牌一 刻 有姓名", "两块铜牌", True),
    ("银戒一\n刻 着平安", "两枚银戒", True),
])
def test_unverifiable_check_needs_the_idea_to_state_the_exact_value(check, idea, dropped):
    assert unverifiable_check(check, idea) is dropped


@pytest.mark.django_db(transaction=True)
def test_precise_checks_absent_from_the_idea_never_gate_the_image(settings, monkeypatch, tmp_path):
    runtime = PromptReviewRuntime(settings, monkeypatch, tmp_path)
    runtime.schedule("prop")
    precise = "钥匙齿长12mm"
    approved = {"views": [{"view": "prop", "prompt": "Approved key.", "checks": ["Usable prop view.", precise],
                           "baseView": "none"}]}
    runtime.prompt_results[:] = [approved, PASS]
    runtime.programmed_reviews[:] = [{"decision": "revise", "issues": [
        {**SIDE_ISSUE, "view": "prop", "criterion": precise},
    ]}, PASS]
    task = runtime.drive(ExecutionState.SUCCEEDED, task_type="prop_asset")

    assert json.loads(runtime.prompt_requests[1].split("\n", 1)[1])["draft"]["views"][0]["checks"] == [
        "Usable prop view.",
    ]
    # The objection cites a removed check, so it is rechecked instead of repairing the image.
    assert len(runtime.review_inputs) == 2
    assert all(fixed["imageReviewChecks"] == {"prop": ["Usable prop view."]} for _, fixed in runtime.review_inputs)
    assert [event[1] for event in runtime.events if event[0] == "seedream"] == ["Approved key."]
    assert task.state == TaskState.COMPLETED and AssetVersion.objects.get().upload.slot == "r0-prop"


@pytest.mark.django_db(transaction=True)
def test_a_review_quoting_only_a_removed_check_is_still_unverified(settings, monkeypatch, tmp_path):
    runtime = PromptReviewRuntime(settings, monkeypatch, tmp_path)
    runtime.schedule("prop")
    precise = "钥匙齿长12mm"
    written = {"views": [{"view": "prop", "prompt": "Approved key.", "checks": ["Usable prop view.", precise],
                          "baseView": "none"}]}
    # The reviewer never saw the removed check, so quoting it is no evidence and must not approve the draft.
    runtime.prompt_results[:] = [written, {"decision": "revise", "issues": [
        prompt_issue(precise, "说明齿长的测量方式。", view="prop"),
    ]}]
    task = runtime.drive(ExecutionState.FAILED, task_type="prop_asset")

    assert task.current_execution.result["error_code"] == "unverified_asset_prompt_review"
    assert all(event[0] != "seedream" for event in runtime.events)


def test_legacy_checkpoint_checks_match_the_filtered_repair_draft():
    precise, kept, idea = "钥匙齿长12mm", "银色钥匙", "一把银色钥匙。"
    entry = {"view": "prop", "prompt": "Key.", "checks": [kept, precise], "baseView": "none"}
    legacy = {
        "approvedPrompts": {"prop": entry}, "previousPrompts": {"prop": entry},
        "promptWork": {"previousDraft": draft("Key.", precise, view="prop"), "attempt": 1}, "round": 1,
    }
    normalized = _checkpoint_without_unverifiable_checks(legacy, idea)
    assert normalized["approvedPrompts"]["prop"]["checks"] == [kept]
    assert normalized["previousPrompts"]["prop"]["checks"] == [kept]
    assert normalized["promptWork"]["previousDraft"]["views"][0]["checks"] == []
    assert normalized["round"] == 1 and entry["checks"] == [kept, precise]
    assert _checkpoint_without_unverifiable_checks(normalized, idea) == normalized
    # The writer copies the old approved checks verbatim; after filtering both sides agree.
    repair = without_unverifiable_checks({"views": [{**entry, "prompt": "Key, repaired."}]}, idea)
    _validate_art_prompt_views(repair, {}, normalized)


BACK_BEFORE = "左手垂于体后，小指根部朝向镜头一侧，淡粉色烫伤疤痕清晰可见"
BACK_AFTER = "左手自然垂放于体后，小指根部朝向镜头一侧，有一道淡粉色旧烫伤疤痕，长度约一小指节"


def scar_draft(back, hair="短黑发齐耳"):
    return {"views": [{"view": "back", "prompt": f"手绘二维动画风格。{hair}，{back}。", "checks": [hair]}]}


def test_recheck_keeps_unresolved_and_rewritten_text_but_drops_settled_text():
    previous, current = scar_draft(BACK_BEFORE), scar_draft(BACK_AFTER)
    prior = [prompt_issue(BACK_BEFORE, "删去‘清晰可见’；改为‘左手垂于体后，小指根部朝向镜头一侧，"
                                       "有一道淡粉色旧烫伤疤痕，长度约一小指节’。", view="back")]
    escalation = prompt_issue(BACK_AFTER, "删去整句关于左手疤痕的描述。", view="back")
    untouched = prompt_issue("短黑发齐耳", "改成‘齐耳短黑发’。", view="back")
    kept, dropped = scoped_recheck_issues([escalation, untouched], current, previous, prior)
    assert kept == [] and [item["dropReason"] for item in dropped] == ["implements_previous_change", "unchanged_text"]

    rewritten = prompt_issue("一道淡粉色旧烫伤疤痕", "Keep the scar faint.", view="back")
    other_prior = [prompt_issue(BACK_BEFORE, "Keep it subtle.", view="back")]
    assert scoped_recheck_issues([rewritten], current, previous, other_prior) == ([rewritten], [])

    unresolved = scar_draft(BACK_BEFORE + "。")
    again = prompt_issue(BACK_BEFORE, "Still says clearly visible.", view="back")
    assert scoped_recheck_issues([again], unresolved, previous, other_prior) == ([again], [])


@pytest.mark.django_db(transaction=True)
def test_recheck_objections_to_settled_text_do_not_block_the_image(settings, monkeypatch, tmp_path):
    runtime = PromptReviewRuntime(settings, monkeypatch, tmp_path)
    runtime.schedule("prop")
    first = "Hand-drawn style. A yellow plane with a sharp nose, wingspan 12cm."
    second = "Hand-drawn style. A yellow plane with a sharp nose."
    runtime.prompt_results[:] = [
        draft(first, view="prop"),
        {"decision": "revise", "issues": [prompt_issue("wingspan 12cm", "Remove the wingspan.", view="prop")]},
        draft(second, view="prop"),
        {"decision": "revise", "issues": [prompt_issue("a sharp nose", "Say pointed nose instead.", view="prop")]},
    ]
    runtime.programmed_reviews[:] = [PASS]
    task = runtime.drive(ExecutionState.SUCCEEDED, task_type="prop_asset")

    assert task.state == TaskState.COMPLETED and runtime.prompt_results == []
    assert [event[1] for event in runtime.events if event[0] == "seedream"] == [second]
    assert "按你上一轮建议写入的文字，不再提出" in runtime.prompt_requests[3]
    assert "必须能在固定输入的 idea 原文中找到" in runtime.prompt_requests[1]
    checkpoint = Dispatch.objects.get(execution=task.current_execution, kind=DispatchKind.MANAGED).payload["checkpoint"]
    [dropped] = checkpoint["promptWork"]["droppedIssues"]
    assert dropped["quote"] == "a sharp nose" and dropped["dropReason"] == "unchanged_text"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(("edit", "recheck_quote"), [
    ("wingspan 12cm", "wingspan 12cm"),
    ("Wingspan: 12 cm", "Wingspan: 12 cm"),
    ("wingspan 12cm", "sharp nose, wingspan 12cm"),
])
def test_recheck_blocks_unresolved_text_that_the_previous_change_told_the_writer_to_remove(
    edit, recheck_quote, settings, monkeypatch, tmp_path,
):
    runtime = PromptReviewRuntime(settings, monkeypatch, tmp_path)
    runtime.schedule("prop")
    quote = "wingspan 12cm"
    change = f"Remove '{quote}'."
    review = {"decision": "revise", "issues": [prompt_issue(quote, change, view="prop")]}
    recheck = {"decision": "revise", "issues": [prompt_issue(recheck_quote, change, view="prop")]}
    runtime.prompt_results[:] = [
        draft(f"A sharp nose, {quote}.", view="prop"), review,
        draft(f"A sharp nose, {edit}.", view="prop"), recheck,
        draft(f"A sharp nose, {edit}.", view="prop"), recheck,
    ]

    task = runtime.drive(ExecutionState.FAILED, task_type="prop_asset")

    assert task.current_execution.result["error_code"] == "asset_prompt_review_blocked"
    assert all(event[0] != "seedream" for event in runtime.events)
    assert runtime.prompt_results == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("earlier_text", ["", "The stand is painted with stripes. "])
def test_prompt_recheck_preserves_a_new_issue_caused_by_deleting_a_negation(
    earlier_text, settings, monkeypatch, tmp_path,
):
    runtime = PromptReviewRuntime(settings, monkeypatch, tmp_path)
    runtime.schedule("prop")
    original = earlier_text + "Paper plane with no stripes, wingspan 12cm."
    defective = earlier_text + "Paper plane with stripes."
    fixed = earlier_text + "Paper plane with no stripes."
    runtime.prompt_results[:] = [
        draft(original, view="prop"),
        {"decision": "revise", "issues": [prompt_issue("wingspan 12cm", "Remove the measurement.", view="prop")]},
        draft(defective, view="prop"),
        {"decision": "revise", "issues": [prompt_issue("with stripes", "Restore the plain paper.", view="prop")]},
        draft(fixed, view="prop"), PASS,
    ]
    runtime.programmed_reviews[:] = [PASS]

    runtime.drive(ExecutionState.SUCCEEDED, task_type="prop_asset")

    assert "Restore the plain paper." in runtime.prompt_requests[4]
    assert [entry[1] for entry in runtime.events if entry[0] == "seedream"] == [fixed]
