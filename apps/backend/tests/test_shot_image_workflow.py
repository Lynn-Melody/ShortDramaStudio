from base64 import b64decode, b64encode
from contextlib import nullcontext
from io import BytesIO
from json import loads
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from PIL import Image
from rest_framework.exceptions import ValidationError

from contracts.agent_platform_v1 import MAX_REVIEW_IMAGES_BYTES
from contracts.production_v1 import ImageProductionConfig, valid_native_video_frame_size, validated
from production.image_production import format_frame
from media.models import AssetVersion, ExecutionUpload
from production.models import Project, Shot
from production.seedream import SEEDREAM_URL
from production.services import create_project
from production.shot_image_workflow import _allowed_views, _media_references
from production.tasks import GlobalAssets
from scheduler.models import Dispatch, DispatchKind, ExecutionState, Task, TaskState
from test_episode_visual_workflow import IDEA, RAINCOAT, UNIFORM, configure, drive
from test_global_visual_workflow import PASS, SIDE_ISSUE, Runtime
from test_production import Pipeline
from test_series_plan_refactor import DESIGN


class ShotImageRuntime(Runtime):
    def __init__(self, settings, monkeypatch, tmp_path, *, foreign_version):
        super().__init__(settings, monkeypatch, tmp_path)
        self.fail_first_generation = False
        self.foreign_version = foreign_version
        self.direction_requests = []
        self.shot_plans = []
        self.shot_reviews = []

    def media_request(self, url, *, json, headers, **options):
        if url.endswith("/generate") and json["taskType"] == "shot_image":
            assert headers["Authorization"] == "Bearer test-image-media" and not options["trust_env"]
            self.shot_plans.append(json["plan"])
            return httpx.Response(200, json=self.fixture.generate(json, headers["Idempotency-Key"]))
        return super().media_request(url, json=json, headers=headers, **options)

    def agent_request(self, method, url, *, params, json, headers, **options):
        if method != "POST" or json["stepVersion"] not in ("shot-composition-v2", "shot-image-review-v1"):
            return super().agent_request(method, url, params=params, json=json, headers=headers, **options)

        identity = {key: json[key] for key in ("projectId", "taskId", "schemaVersion", "executionId")}
        path = f"/internal/v1/executions/{identity['executionId']}"
        scope = {key: value for key, value in identity.items() if key != "executionId"}
        response = self.api.get(path + "/agent-context", scope)
        assert response.status_code == 200
        fixed = response.json()["fixedInput"]
        assert fixed["shotNumber"] == 1 and "shotImageAgents" not in fixed
        if json["stepVersion"] == "shot-image-review-v1":
            assert fixed["imageReviewViews"] == ["frame", "all"]
            self.shot_reviews.append(json)
            for ref in json["inputRefs"]:
                grant = self.api.post(path + "/agent-input-reads", {
                    **identity, "versionId": ref["versionId"],
                }, format="json")
                assert grant.status_code == 200
                raw, _ = self.storage.objects[grant.json()["url"].split("/", 3)[-1]]
                with Image.open(BytesIO(raw)) as reference:
                    reference.verify()
            return super().agent_request(method, url, params=params, json=json, headers=headers, **options)

        assert "candidateUploadId" not in fixed
        assert json["stepKey"] == "shot-image.compose"
        self.direction_requests.append(json)
        for ref in json.get("inputRefs", ()):
            grant = self.api.post(path + "/agent-input-reads", {**identity, "versionId": ref["versionId"]}, format="json")
            assert grant.status_code == 200
            assert self.storage.objects[grant.json()["url"].split("/", 3)[-1]][0]
        selections = [
            {"assetKey": ref["assetKey"], "versionId": ref["versionId"],
             "view": "side" if ref["kind"] == "character" else "whole"}
            for ref in fixed["assets"]
        ]
        if self.foreign_version:
            selections[0]["versionId"] = str(uuid4())
        run = {
            "id": str(uuid4()), "agentId": json["agentId"], "sessionId": str(uuid4()), "turnId": str(uuid4()),
            "turnNo": 1, "status": "succeeded", "deadlineAt": json["deadlineAt"], "error": None,
            "result": {"schemaVersion": "shot-composition-v2", "data": {
                "prompt": "A side-on view of Mei with her hand on the counter.", "references": selections,
            }},
        }
        self.runs[run["id"]] = run
        return httpx.Response(202, json=run)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("outcome", ["pass", "manual", "foreign_version"])
def test_native_shot_image_uses_fixed_views_and_skips_continuation(outcome, settings, monkeypatch, tmp_path):
    runtime = ShotImageRuntime(settings, monkeypatch, tmp_path, foreign_version=outcome == "foreign_version")
    review = PASS if outcome == "pass" else {"decision": "manual", "issues": [{
        "view": "frame", "location": "Counter", "evidence": "The hand is hidden", "acceptance": "Show the hand.",
    }]}
    runtime.programmed_reviews[:] = [PASS, PASS, review]
    reviewer = configure(settings)
    director = str(uuid4())
    settings.SHOT_IMAGE_AGENTS = {"director": director}
    project, _ = create_project(IDEA)
    settings.SHOT_IMAGE_AGENTS = {"director": str(uuid4())}
    assert create_project(IDEA, project_id=project.pk)[1].input["shotImageAgents"] == {
        "director": director, "reviewer": reviewer, "readReferences": True,
    }
    pipeline = Pipeline()
    runtime.scheduler.set_enabled(project.pk, True)

    failures = Task.objects.filter(task_type="shot_image", current_execution__state=ExecutionState.FAILED)
    if outcome == "pass":
        drive(runtime, pipeline, lambda: any(
            inputs["shotNumber"] == 2 for _, inputs in pipeline.requests("shot_video")
        ), include_continuation=True)
    else:
        drive(runtime, pipeline, failures.exists, include_continuation=True)

    [direction] = runtime.direction_requests
    assert direction["agentId"] == director
    assert "sessionName" not in direction and "preserveTurns" not in direction
    assert "shot_image" not in [request.task_type for request, _ in pipeline.calls]
    assert not Dispatch.objects.filter(execution__task__task_type="shot_image", execution__task__input__shotNumber=2,
                                       kind__in=(DispatchKind.WORKFLOW, DispatchKind.MANAGED)).exists()
    if outcome == "foreign_version":
        assert failures.get().current_execution.result["error_code"] == "invalid_shot_image_reference"
        assert runtime.shot_plans == runtime.shot_reviews == []
        return

    [plan] = runtime.shot_plans
    assert plan["instructions"] == "A side-on view of Mei with her hand on the counter."
    side = next(ref for ref in plan["references"] if ref["assetKey"] == "mei-uniform")
    assert side["view"] == "side"
    with Image.open(BytesIO(b64decode(side["base64"]))) as crop:
        assert crop.size == (24, 32) and crop.getpixel((0, 0)) == (0, 192, 0)
    [shot_review] = runtime.shot_reviews
    assert shot_review["agentId"] == reviewer
    assert {ref["versionId"] for ref in shot_review["inputRefs"]} == {
        ref["versionId"] for ref in plan["references"]
    }

    if outcome == "manual":
        assert failures.get().current_execution.result["error_code"] == "image_review_needs_confirmation"
        assert not AssetVersion.objects.filter(asset__kind="image").exists()
        assert not Task.objects.filter(task_type="make_shot").exists()
        return

    continuation = Task.objects.get(task_type="shot_image", input__shotNumber=2)
    assert continuation.state == TaskState.COMPLETED and continuation.output == {"image": None}
    assert continuation.completion_reason == "续拍首帧取自上一镜实际视频"
    ordinary, follow_up = sorted(
        (inputs for request, inputs in pipeline.calls if request.task_type == "shot_video"),
        key=lambda inputs: inputs["shotNumber"],
    )
    adopted = AssetVersion.objects.get(asset__kind="image")
    assert str(adopted.upload_id) == runtime.audits[-1][0]
    assert ordinary["firstFrame"]["versionId"] == str(adopted.pk)
    previous = Shot.objects.get(episode__project=project, episode__number=1, number=1)
    assert follow_up["firstFrame"] is None and follow_up["continuation"]["source"] == previous.video["video"]


def test_legacy_character_uses_its_single_image_without_cropping(monkeypatch):
    image = Image.new("RGB", (48, 24), "yellow")
    stream = BytesIO()
    image.save(stream, format="PNG")
    raw = stream.getvalue()
    execution = SimpleNamespace(task=SimpleNamespace(task_type="character_asset"))
    upload = SimpleNamespace(slot="main", content_type="image/png", execution=execution)
    version = SimpleNamespace(asset=SimpleNamespace(kind="character"), upload=upload)
    assert _allowed_views(version, set()) == ("whole",)
    monkeypatch.setattr("production.shot_image_workflow.read_upload_image", lambda source: (raw, image))
    selection = {"assetKey": "legacy-character", "versionId": str(uuid4()), "view": "whole"}
    [reference] = _media_references([(selection, selection, version)], MAX_REVIEW_IMAGES_BYTES)
    assert b64decode(reference["base64"]) == raw


@pytest.mark.django_db(transaction=True)
def test_seedream_shot_uses_directors_prompt_and_fixed_reference_views(settings, monkeypatch, tmp_path):
    runtime = ShotImageRuntime(settings, monkeypatch, tmp_path, foreign_version=False)
    runtime.programmed_reviews[:] = [PASS, PASS, PASS]
    configure(settings)
    settings.SHOT_IMAGE_AGENTS = {"director": str(uuid4())}
    settings.SEEDREAM_IMAGES = True
    settings.SEEDREAM_API_KEY = "test-ark-key"
    project, _ = create_project(IDEA)
    pipeline = Pipeline()
    requests = []

    def ark(method, url, *, json, **kwargs):
        assert method == "POST" and url == SEEDREAM_URL
        requests.append(json)
        picture = BytesIO()
        color = "green" if "标准侧面" in json["prompt"] else "red"
        Image.new("RGB", (24, 32), color).save(picture, format="JPEG")
        return nullcontext(httpx.Response(200, json={"data": [{"b64_json": b64encode(picture.getvalue()).decode()}]}))

    monkeypatch.setattr(httpx, "stream", ark)
    runtime.scheduler.set_enabled(project.pk, True)
    drive(runtime, pipeline, lambda: AssetVersion.objects.filter(asset__kind="image").exists(),
          include_continuation=True)

    [shot] = [body for body in requests if "A side-on view of Mei" in body["prompt"]]
    assert len(shot["image"]) == 2
    green_crops = []
    for ref in shot["image"]:
        assert ref.startswith("data:image/png;base64,")
        with Image.open(BytesIO(b64decode(ref.split(",", 1)[1]))) as image:
            if image.getpixel((0, 0))[1] > 120:
                green_crops.append(image.size)
    assert green_crops == [(24, 32)]
    assert AssetVersion.objects.get(asset__kind="image").upload.content_type == "image/jpeg"
    assert not runtime.shot_plans and len(runtime.shot_reviews) == 1


class ArtDirectorRuntime(ShotImageRuntime):
    def __init__(self, settings, monkeypatch, tmp_path):
        super().__init__(settings, monkeypatch, tmp_path, foreign_version=False)
        self.art_turns = {}
        self.art_receipts = {}
        self.ark_requests = {}
        self.replay = None

        def ark(method, url, *, json, **options):
            assert url == SEEDREAM_URL and method == "POST"
            prompt = json["prompt"]
            assert prompt not in self.ark_requests or "A side-on view" in prompt
            self.ark_requests[prompt] = json
            raw = BytesIO()
            colors = {"front": "red", "side": "yellow", "back": "blue", "repaired": "green"}
            Image.new("RGB", (24, 32), colors.get(prompt.rsplit(" ", 1)[-1], "purple")).save(raw, format="JPEG")
            return nullcontext(httpx.Response(200, json={"data": [{"b64_json": b64encode(raw.getvalue()).decode()}]}))

        monkeypatch.setattr(httpx, "stream", ark)

    def agent_request(self, method, url, *, params, json, headers, **options):
        if method == "GET":
            return super().agent_request(method, url, params=params, json=json, headers=headers, **options)
        if json["stepVersion"] == "global-image-review-v2":
            repair = [{"criterion": "The navy coat is visible.", **SIDE_ISSUE}]
            task = Task.objects.get(pk=json["taskId"])
            self.programmed_reviews[:] = [
                {"decision": "revise", "issues": repair}
                if task.input["asset"]["assetKey"] == UNIFORM["assetKey"] and json["stepKey"] == "image-review.0"
                else PASS
            ]
        if json["stepVersion"] == "shot-image-review-v1":
            self.programmed_reviews[:] = [PASS]
        if json["role"] not in ("art_director", "image_prompt_reviewer"):
            return super().agent_request(method, url, params=params, json=json, headers=headers, **options)

        scope = {key: json[key] for key in ("projectId", "taskId", "schemaVersion")}
        identity = {**scope, "executionId": json["executionId"]}
        path = f"/internal/v1/executions/{json['executionId']}"
        context = self.api.get(path + "/agent-context", scope).json()
        fixed = context["fixedInput"]
        assert fixed["idea"] == IDEA and fixed["visualGuide"] == "warm interiors"
        asset = fixed["asset"]["assetKey"]
        if json["role"] == "art_director":
            assert json["stepVersion"] == "art-asset-prompt-v1"
            key = (json["executionId"], json["stepKey"])
            if key in self.art_receipts:
                previous, run = self.art_receipts[key]
                assert previous == json
                self.replay = key
                return httpx.Response(200, json=run)
            brief = loads(json["prompt"].split("\n", 1)[1])
            views = brief["views"]
            repaired = "approvedDraftTurn" in brief
            if asset in (UNIFORM["assetKey"], RAINCOAT["assetKey"]):
                assert fixed["characterDesign"] == DESIGN and fixed["asset"]["characterId"] == "mei"
            if asset == RAINCOAT["assetKey"]:
                [ref] = context["inputRefs"]
                assert [ref] == json["inputRefs"] == fixed["designReferences"]
                assert ref["assetKey"] == UNIFORM["assetKey"]
                grant = self.api.post(path + "/agent-input-reads", {**identity, "versionId": ref["versionId"]}, format="json")
                assert grant.status_code == 200
            if repaired:
                assert set(views) == {"side"}
                assert brief["approvedChecks"] == {"side": ["The navy coat is visible."]}
                assert brief["imageReviewIssues"] == [{"criterion": "The navy coat is visible.", **SIDE_ISSUE}]
            result = {"views": [
                {"view": view, "prompt": f"{asset} {view}" + (" repaired" if repaired else ""),
                 "baseView": "front" if view in ("side", "back") else "overview" if view == "reverse" else "none",
                 "checks": ["The navy coat is visible."] if asset == UNIFORM["assetKey"] else [],
                 **({"referenceVersionId": ref["versionId"]} if asset == RAINCOAT["assetKey"] and view == "front" else {})}
                for view in views
            ]}
            turns = self.art_turns.setdefault(json["sessionName"], [])
            turns.append(json)
            turn = len(turns)
        else:
            assert json["stepVersion"] == "asset-prompt-review-v2"
            result, turn = PASS, 1
        run = {
            "id": str(uuid4()), "agentId": json["agentId"], "sessionId": str(uuid4()), "turnId": str(uuid4()),
            "turnNo": turn, "status": "succeeded", "deadlineAt": json["deadlineAt"], "error": None,
            "result": {"schemaVersion": json["stepVersion"], "data": result},
        }
        self.runs[run["id"]] = run
        if json["role"] == "art_director":
            self.art_receipts[key] = (json, run)
            if repaired:
                raise httpx.ReadTimeout("The repair was accepted before losing its response")
        return httpx.Response(202, json=run)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("outcome", ["pass", "manual", "uncited-pass", "uncited-uncited", "unbound"])
def test_image_producer_gateway_replays_and_records_reported_cost(outcome, settings, monkeypatch, tmp_path):
    producer = str(uuid4())

    class GatewayRuntime(ArtDirectorRuntime):
        def media_request(self, url, *, json, headers, **options):
            try:
                response = super().media_request(url, json=json, headers=headers, **options)
            except httpx.ReadTimeout:
                # The accepted media job stays fixed even if this Worker is configured differently on retry.
                settings.SEEDREAM_IMAGES = True
                settings.SEEDREAM_API_KEY = ""
                raise
            if not url.endswith("/generate"):
                return response
            assert json["plan"]["production"] == {
                "assetKey": "fixture-prop", "workflowVersion": "image-production-v1", "operation": "generate",
            }
            assert json["plan"]["instructions"] == "fixture-prop prop"
            return httpx.Response(200, json={**response.json(), "production": {
                "model": "approved-image-model", "modelVersion": "vendor-snapshot",
                "providerWorkflowVersion": "authorized-workflow-v3", "prompt": "fixture-prop prop",
                "cost": {"amountMinor": 7, "currency": "CNY"},
            }})

        def agent_request(self, method, url, *, params, json, headers, **options):
            if method == "POST" and json["stepVersion"] == "image-production-check-v1":
                assert json["agentId"] == producer
                if outcome == "unbound":
                    return httpx.Response(400, json={"agentId": ["This Agent is not bound."]})
                if self.check_receipt is not None:
                    original, reply = self.check_receipt
                    assert json == original
                    return httpx.Response(200, json=reply)
                self.programmed_reviews[:] = [{"outcome": "consistent", "findings": []}]
                reply = Runtime.agent_request(self, method, url, params=params, json=json, headers=headers, **options)
                self.check_receipt = json, reply.json()
                raise httpx.ReadTimeout("The accepted check response was lost")
            if method == "POST" and json["stepVersion"] == "global-image-review-v2":
                self.reviews.append(json)
                again = json["stepKey"].endswith(".recheck")
                if outcome == "manual":
                    self.programmed_reviews[:] = [{"decision": "manual", "issues": [{
                        "view": "prop", "criterion": "结构崩坏", "location": "Pass",
                        "evidence": "Unreadable shape", "acceptance": "Recognizable pass",
                    }]}]
                elif outcome == "uncited-uncited" or (outcome == "uncited-pass" and not again):
                    self.programmed_reviews[:] = [{"decision": "revise", "issues": [{
                        "view": "prop", "criterion": "细节偏好", "location": "Pass",
                        "evidence": "Paper color", "acceptance": "Brighter paper",
                    }]}]
                else:
                    self.programmed_reviews[:] = [PASS]
                return Runtime.agent_request(self, method, url, params=params, json=json, headers=headers, **options)
            return super().agent_request(method, url, params=params, json=json, headers=headers, **options)

    runtime = GatewayRuntime(settings, monkeypatch, tmp_path)
    runtime.check_receipt, runtime.reviews = None, []
    runtime.fail_first_generation = True
    settings.SEEDREAM_IMAGES = False
    reviewer, art_director, prompt_reviewer = map(str, (uuid4(), uuid4(), uuid4()))
    schedule, _ = runtime.scheduler.create_schedule(GlobalAssets, {
        "assets": [{"assetKey": "fixture-prop", "kind": "prop", "title": "Pass", "description": "Paper pass"}],
        "visualGuide": "warm interiors",
        "imageReviewer": reviewer, "imageProduction": {"agent": producer},
        "assetPromptAgents": {"writer": art_director, "reviewer": prompt_reviewer, "writerVersion": "art-asset-prompt-v1"},
    })
    Project.objects.create(schedule=schedule, idea=IDEA)
    runtime.scheduler.set_enabled(schedule.pk, True)
    approved = outcome in ("pass", "uncited-pass")
    asset = runtime.drive(ExecutionState.SUCCEEDED if approved else ExecutionState.FAILED, task_type="prop_asset")

    assert len(runtime.generation_calls) == 2 and runtime.generation_calls[0] == runtime.generation_calls[1]
    if outcome.startswith("uncited"):
        original, recheck = runtime.reviews
        assert original["agentId"] == recheck["agentId"] and original["sessionName"] == recheck["sessionName"]
        assert recheck["stepKey"] == original["stepKey"] + ".recheck"
        assert runtime.audits[-1][0] == runtime.audits[-2][0]
    if not approved:
        assert not AssetVersion.objects.filter(asset__asset_key="fixture-prop").exists()
        expected_code = {
            "manual": "image_review_needs_confirmation",
            "uncited-uncited": "image_review_unverified",
            "unbound": "agent_workflow_http_400",
        }[outcome]
        assert asset.current_execution.result["error_code"] == expected_code
        checkpoint = asset.current_execution.dispatches.get(kind=DispatchKind.MANAGED).payload["checkpoint"]
        if outcome == "unbound":
            assert "productionCheck" not in checkpoint and not runtime.reviews
        else:
            assert checkpoint["productionCheck"]["outcome"] == "consistent"
        return
    report = asset.output["imageProduction"]
    [image] = report["images"]
    [candidate] = report["candidates"]
    assert image["prompt"] == "fixture-prop prop" and image["promptSource"] == "provider"
    assert image["model"] == "approved-image-model" and image["modelVersion"] == "vendor-snapshot"
    assert image["providerWorkflowVersion"] == "authorized-workflow-v3" and image["modelVersionSource"] == "provider"
    assert image["cost"] == {"amountMinor": 7, "currency": "CNY"}
    assert image["requestId"] == runtime.generation_calls[0][1]
    assert image["assetKey"] == "fixture-prop" and "shotId" not in image
    assert candidate["consistencyCheck"]["outcome"] == "consistent" and candidate["review"] == PASS
    if outcome == "uncited-pass":
        assert candidate["earlierReview"]["decision"] == "revise"
    version = AssetVersion.objects.get(pk=asset.output["asset"]["versionId"])
    assert candidate["uploadId"] == image["uploadId"] == str(version.upload_id)


@pytest.mark.parametrize("size, expected", [
    ((300, 750), None), ((320, 1280), (320, 800)), ((24, 32), (300, 400)), ((6100, 2440), (6000, 2400)),
])
def test_first_frame_normalization_uses_native_video_limits(size, expected):
    formatted = format_frame(Image.new("RGB", size, "blue"))
    if expected is None:
        assert formatted is None
    else:
        with Image.open(BytesIO(formatted)) as image:
            assert image.size == expected and valid_native_video_frame_size(*image.size)


@pytest.mark.parametrize("width,height", [(256, 256), (400, 1600), (6001, 2401), (5000, 5000)])
def test_project_rejects_incompatible_native_frame_size(width, height):
    with pytest.raises(ValidationError):
        validated(ImageProductionConfig, {"agent": str(uuid4()), "frameSize": {"width": width, "height": height}})


@pytest.mark.django_db(transaction=True)
def test_art_director_repairs_side_with_locked_front_and_hands_adopted_version_to_storyboard(settings, monkeypatch, tmp_path):
    runtime = ArtDirectorRuntime(settings, monkeypatch, tmp_path)
    configure(settings)
    settings.ASSET_PROMPT_AGENTS = {"reviewer": str(uuid4())}
    settings.SHOT_IMAGE_AGENTS = {"director": str(uuid4())}
    settings.SEEDREAM_IMAGES = True
    settings.SEEDREAM_API_KEY = "fixture"
    project, _ = create_project(IDEA)
    runtime.scheduler.set_enabled(project.pk, True)
    drive(runtime, Pipeline(), lambda: AssetVersion.objects.filter(asset__asset_key=RAINCOAT["assetKey"]).exists(),
          visual_plan={"visualGuide": "warm interiors", "characterDesigns": [DESIGN],
                       "assets": [{**UNIFORM, "characterId": "mei"}]},
          raincoat={**RAINCOAT, "characterId": "mei"})

    uniform = Task.objects.get(task_type="character_asset", input__asset__assetKey=UNIFORM["assetKey"])
    raincoat = Task.objects.get(task_type="character_asset", input__asset__assetKey=RAINCOAT["assetKey"])
    original, repair = runtime.art_turns[f"{project.pk}/{uniform.pk}/art"]
    assert original["agentId"] == repair["agentId"] == settings.SERIES_PLAN_AGENTS["artDirector"]
    assert "preserveTurns" not in original and repair["preserveTurns"] == [1]
    assert runtime.replay == (repair["executionId"], repair["stepKey"])
    assert len(runtime.art_turns[f"{project.pk}/{raincoat.pk}/art"]) == 1

    requests = runtime.ark_requests
    front = uniform.current_execution.uploads.get(slot="r0-front")
    front_bytes, mime = runtime.storage.objects[front.object_key]
    front_ref = [f"data:{mime};base64,{b64encode(front_bytes).decode()}"]
    assert "image" not in requests["mei-uniform front"]
    assert requests["mei-uniform side"]["image"] == requests["mei-uniform back"]["image"] == front_ref
    assert requests["mei-uniform side repaired"]["image"] == front_ref
    assert "mei-uniform front repaired" not in requests and "mei-uniform back repaired" not in requests

    fixed_reviews = [fixed for _, fixed in runtime.review_inputs
                     if fixed.get("asset", {}).get("assetKey") == UNIFORM["assetKey"]]
    assert fixed_reviews[0]["imageReviewChecks"] == fixed_reviews[1]["imageReviewChecks"]
    slots = [ExecutionUpload.objects.get(pk=entry["uploadId"]).slot for entry in fixed_reviews[1]["imageReviewViewUploads"]]
    assert slots == ["r0-front", "r1-side", "r0-back"]
    version = AssetVersion.objects.get(pk=uniform.output["asset"]["versionId"])
    assert version.upload.slot == "r1-sheet"
    assert any(uniform.output["asset"] in req["inputRefs"] for req in runtime.direction_requests)
    assert requests["mei-raincoat front"]["image"] == [
        "data:image/png;base64," + b64encode(runtime.storage.objects[version.upload.object_key][0]).decode(),
    ]
    shot = next(body for prompt, body in requests.items() if "A side-on view" in prompt)
    crops = []
    for item in shot["image"]:
        with Image.open(BytesIO(b64decode(item.split(",", 1)[1]))) as reference:
            red, green, blue = reference.getpixel((0, 0))
            if green > 120 and max(red, blue) < 10:
                crops.append(reference.size)
    assert crops == [(24, 32)]
