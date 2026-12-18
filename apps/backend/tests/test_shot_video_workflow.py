import json
import shutil
import subprocess
import wave
from array import array
from base64 import b64decode, b64encode
from collections import Counter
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
from production.models import CharacterVoiceDecision, Shot, VideoSubmission
from production.seedream import SEEDREAM_URL
from production.services import create_project
from production.shot_video_workflow import TASKS_URL, _producer_decision, _reserve_generation
from scheduler.models import Dispatch, DispatchKind, Task, TaskState
from scheduler.service import PROVIDER_CHECK
from scheduler.tasks import Completed
from scheduler.worker import DeliveryError, Worker, configured_scheduler
from studio import agent_workflows
from studio.agent_workflows import advance_workflow
from test_episode_visual_workflow import RAINCOAT, UNIFORM
from professional_sample import fake_result
from test_production import CUE, LINE, SCENE, VOICEOVER
from test_series_plan_refactor import APPROVED, DESIGN, IDEA, STORY, VISUAL, AgentRuntime


EPISODES = [*STORY["episodes"], {"title": "Return", "outline": "Mei returns to close the booth."}]
MODEL = "doubao-seedance-2-5-260628"
DIRECTOR = "The conductor watches the carriage doors close."
SECOND = {**LINE, "lineId": "attendant", "speaker": "Attendant", "text": "Your pass."}
RESULT_URL = "https://example.tos-cn-beijing.volces.com/shot.mp4?token=secret"
DESCRIPTION = "成年人的普通话声线，中音区，节奏平稳，吐字清楚。"


class PrivateObjects:
    def __init__(self):
        self.objects = {}

    def close(self):
        pass

    def put_object(self, Bucket, Key, Body, ContentType, ContentLength, Metadata=None, **_):
        assert Bucket == "test-media" and Key not in self.objects
        data = Body.read() if hasattr(Body, "read") else Body
        assert len(data) == ContentLength
        self.objects[Key] = (data, ContentType, Metadata or {})

    def head_object(self, Bucket, Key):
        if Key not in self.objects:
            raise ClientError({"ResponseMetadata": {"HTTPStatusCode": 404}}, "HeadObject")
        data, mime, metadata = self.objects[Key]
        return {"ContentLength": len(data), "ContentType": mime, "Metadata": metadata, "ETag": '"test"'}

    def get_object(self, Bucket, Key):
        return {**self.head_object(Bucket, Key), "Body": BytesIO(self.objects[Key][0])}


class NativePipeline:
    def __init__(self, settings, monkeypatch, *, dialogue=(), auditions=(), response="pending", cut=None):
        self.scheduler = configured_scheduler()
        self.worker = Worker(self.scheduler, advance_workflow=self.advance, managed_prepare_outputs=prepare_workflow_outputs)
        self.full_pipeline = False
        self.agent = AgentRuntime(settings, monkeypatch)
        self.agent.art_fails = self.agent.drop_response = False
        characters = [{**role, "voiceDescription": f"{role['name']}：{DESCRIPTION}"} for role in (
            *STORY["characters"], {"name": "Attendant", "profile": "Station staff"},
        )] if auditions else []
        self.agent.revision["draft"] = {**STORY, "characters": characters}
        self.agent.art = {
            **VISUAL, "assets": [SCENE],
            "characterDesigns": [
                {**DESIGN, "name": role["name"], "characterId": role["name"].lower()} for role in characters
            ],
        }
        settings.SEEDANCE_API_KEY = "seedance-fixture"
        settings.STUDIO_MEDIA_BUCKET = "test-media"
        settings.MINIMAX_API_KEY = "voice-fixture"
        self.storage = PrivateObjects()
        self.dialogue, self.auditions, self.response, self.cut = dialogue, auditions, response, cut
        self.audition_requests = Counter()
        self.posts, self.polls, self.downloads = [], [], []
        self.video_plan = {"decision": "produce", "instructions": "Keep still."}
        self.generated = b""
        image = BytesIO()
        Image.new("RGB", (320, 320), (0, 0, 255)).save(image, format="PNG")
        self.first_frame = image.getvalue()
        monkeypatch.setattr(httpx, "request", self.request)
        monkeypatch.setattr(httpx, "post", self.audition)
        monkeypatch.setattr(httpx, "put", self.voice_upload)
        monkeypatch.setattr(httpx, "stream", self.download)
        for path in ("media.workflow_outputs", "production.global_visual_workflow", "production.shot_video_workflow"):
            monkeypatch.setattr(f"{path}.storage_client", lambda: self.storage)
        monkeypatch.setattr("media.uploads.sign_upload", lambda upload, deadline: (
            f"http://objects/{upload.object_key}", {"Content-Type": upload.content_type}, deadline,
        ))

    def request(self, method, url, **kwargs):
        if not url.startswith(TASKS_URL):
            return self.agent.request(method, url, **kwargs)
        assert kwargs["headers"]["Authorization"] == "Bearer seedance-fixture"
        assert not kwargs["trust_env"]
        if method == "POST":
            self.posts.append(json.loads(kwargs["content"]))
            if submission := VideoSubmission.objects.order_by("-id").first():
                assert not _reserve_generation(self.scheduler, submission.execution,
                                               submission.step, kwargs["content"])
            if self.response == "unknown":
                raise httpx.ReadTimeout("Connection lost after submission")
            return httpx.Response(200, json={"id": f"seedance-{len(self.posts)}"})
        job_id = url.rsplit("/", 1)[-1]
        self.polls.append(job_id)
        if self.response == "failed":
            return httpx.Response(200, json={"id": job_id, "model": MODEL, "status": "failed",
                                             "error": {"code": "InternalError", "message": "Job failed"}})
        if self.response == "pending":
            if self.polls.count(job_id) == 1:
                raise httpx.ReadTimeout("Status endpoint temporarily unavailable")
            if self.polls.count(job_id) == 2:
                return httpx.Response(200, json={"id": job_id, "status": "running"})
        return httpx.Response(200, json={
            "id": job_id, "status": "succeeded", "model": MODEL, "content": {"video_url": RESULT_URL},
            **({"cost": {"amountMinor": 120, "currency": "CNY"}, "usage": {"total_tokens": 200, "extra": "unused"}}
               if "Steady camera." in self.posts[int(job_id.split("-")[-1]) - 1]["content"][0]["text"] else {}),
        })

    def download(self, method, url, **kwargs):
        assert url == RESULT_URL and "headers" not in kwargs
        self.downloads.append(url)
        return nullcontext(httpx.Response(200, content=self.generated, request=httpx.Request(method, url)))

    def audition(self, url, *, json, headers, **_):
        assert url == "https://api.minimax.cn/v1/voice_design"
        assert headers["Authorization"] == "Bearer voice-fixture"
        name = json["prompt"].split("：")[0]
        index = self.audition_requests[name]
        self.audition_requests[name] += 1
        return httpx.Response(200, json={
            "base_resp": {"status_code": 0}, "trial_audio": self.auditions[name][index].hex(),
        })

    def voice_upload(self, url, *, content, headers, **_):
        self.storage.put_object(
            "test-media", url.removeprefix("http://objects/"), content, headers["Content-Type"], len(content),
        )
        return httpx.Response(200, request=httpx.Request("PUT", url))

    def advance(self, request, inputs, checkpoint):
        if self.full_pipeline or request.name in ("series_story", "series_visual_plan", "character_voice", "native_rough_cut"):
            return advance_workflow(request, inputs, checkpoint)
        if request.name == "native_shot_video":
            def produce(method, path, request, *, params=None, data=None):
                if method == "POST":
                    return {"id": data["stepVersion"]}
                version = path.rsplit("/", 1)[-1]
                output = self.video_plan if version == "video-production-plan-v1" else {"decision": "pass"}
                return {"status": "succeeded", "turnNo": 1, "result": {"schemaVersion": version, "data": output}}

            return agent_workflows.advance_native_shot_video(request, inputs, checkpoint, produce)
        if request.name == "episode_script":
            script = " ".join([DIRECTOR, *(line["text"] for line in self.dialogue)])
            return Completed({"data": {"script": script, "nextEpisodeHandoff": ""}, "outputs": []})
        if request.name == "episode_breakdown":
            shot = {
                "sceneId": "station", "description": DIRECTOR, "estimatedDurationMs": 4000,
                "assetKeys": [], "dialogue": list(self.dialogue), "sound": [CUE], "transition": "cut",
                "sourceParagraphs": [1],
            }
            shots = [shot]
            if self.dialogue or self.cut is not None:
                following = {**shot, "transition": "continue", "description": "The same carriage moves.", "dialogue": []}
                if self.cut is not None:
                    following["sourceOutMs"] = self.cut
                shots.append(following)
            return Completed({"data": {"shots": shots, "assets": []}, "outputs": []})
        assert request.task_type in ("scene_asset", "shot_image")
        outcome = fake_result(request.task_type, inputs)
        if inputs.get("shot", {}).get("transition") == "continue":
            return Completed({"data": {"design": outcome.output["data"]["design"]}, "outputs": []})
        for descriptor in outcome.output["outputs"]:
            data, mime = self.first_frame, "image/png"
            upload = ExecutionUpload.objects.create(
                id=descriptor["uploadId"], execution_id=request.execution_id, slot=descriptor["slot"], bucket="test-media",
                object_key=descriptor["uploadId"], size_bytes=len(data), content_type=mime,
            )
            self.storage.put_object(upload.bucket, upload.object_key, data, mime, len(data))
        return outcome

    def tick_until(self, predicate):
        for _ in range(240):
            if predicate():
                return
            Dispatch.objects.filter(kind=DispatchKind.MANAGED, delivered_at__isnull=True).exclude(
                payload__name="character_voice", payload__checkpoint__auditionsReady=True,
                execution__charactervoicedecision__isnull=True,
            ).update(available_at=timezone.now())
            Worker(self.scheduler, advance_workflow=self.advance,
                   managed_prepare_outputs=prepare_workflow_outputs).tick()
        pytest.fail(f"Native video pipeline stalled: {list(Task.objects.exclude(state=TaskState.COMPLETED).values_list(
            'task_type', 'state', 'blocked_reason', 'current_execution__result',
        ))}")


def generated_media(tmp_path, *, with_audio=True, color="red", size="320x320", rate=25, duration=4):
    tmp_path.mkdir(exist_ok=True)
    output = tmp_path / "seedance-result.mp4"
    sources = ["-f", "lavfi", "-i", f"color=c={color}:s={size}:r={rate}"]
    if with_audio:
        sources += ["-f", "lavfi", "-i", "sine=frequency=800:sample_rate=24000"]
    subprocess.run(["ffmpeg", "-v", "error", *sources, "-t", str(duration), "-c:v", "libx264",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", str(output)], check=True, timeout=15)
    return output.read_bytes()


def audition_clip(frequency):
    return subprocess.check_output([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"sine=frequency={frequency}:sample_rate=24000",
        "-t", "5", "-c:a", "libmp3lame", "-f", "mp3", "pipe:1",
    ], timeout=10)


def reference_frequency(content):
    raw = b64decode(content["audio_url"]["url"].removeprefix("data:audio/wav;base64,"))
    with wave.open(BytesIO(raw)) as wav:
        assert wav.getnframes() == 72_000 and wav.getframerate() == 24_000
        samples = memoryview(wav.readframes(wav.getnframes())).cast("h")
    upward = sum(left < 0 <= right for left, right in zip(samples, samples[1:]))
    return upward / 3


requires_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
                                     reason="This media integration requires FFmpeg and FFprobe.")
pytestmark = pytest.mark.django_db(transaction=True)


@requires_ffmpeg
@pytest.mark.parametrize("cut", [None, 3200])
def test_fixed_voices_and_continuation_at_project_entry(cut, settings, monkeypatch, tmp_path, django_user_model):
    auditions = {
        "Mei": [audition_clip(200), audition_clip(450)],
        "Attendant": [audition_clip(300), audition_clip(600)],
    }
    pipeline = NativePipeline(settings, monkeypatch, dialogue=[SECOND, LINE, VOICEOVER], auditions=auditions, cut=cut)
    pipeline.generated = generated_media(tmp_path)
    project, root = create_project(IDEA)
    assert create_project(IDEA, project_id=project.pk)[1].input == root.input
    pipeline.scheduler.set_enabled(project.pk, True)
    pipeline.tick_until(lambda: AssetVersion.objects.filter(asset__kind="audio").count() == 4)
    assert pipeline.posts == []
    api = APIClient()
    api.force_login(django_user_model.objects.create_user(username="producer"))
    adopted = {}
    for voice in Task.objects.filter(task_type="character_voice").select_related("current_execution"):
        candidate = AssetVersion.objects.get(upload__execution=voice.current_execution, upload__slot__startswith="audition-2-")
        endpoint = f"/api/v1/projects/{project.pk}/tasks/{voice.pk}/character-voice"
        assert api.post(endpoint, {"executionId": str(voice.current_execution_id), "versionId": str(candidate.pk)},
                        format="json").status_code == 204
        adopted[voice.input["asset"]["title"]] = str(candidate.pk)
    assert CharacterVoiceDecision.objects.count() == 2
    pipeline.tick_until(lambda: bool(pipeline.posts))
    assert len(pipeline.posts) == 1
    [first] = Task.objects.filter(task_type="shot_video")
    assert [voice["asset"]["versionId"] for voice in first.input["voices"]] == [adopted["Attendant"], adopted["Mei"]]
    data = pipeline.posts[0]
    assert data["model"] == MODEL and data["generate_audio"] and data["output_format"] == "mp4"
    assert [row["role"] for row in data["content"][1:]] == ["reference_image", "reference_audio", "reference_audio"]
    text = data["content"][0]["text"]
    assert DIRECTOR in text and CUE["description"] in text
    assert '人物 "Attendant" 的所有台词只使用 @音频1' in text
    assert '人物 "Mei" 的所有台词只使用 @音频2' in text
    assert text.index("Your pass.") < text.index("Wait!") < text.index("Nobody heard.")
    assert reference_frequency(data["content"][2]) == pytest.approx(600, abs=2)
    assert reference_frequency(data["content"][3]) == pytest.approx(450, abs=2)

    if cut:
        pipeline.tick_until(lambda: Task.objects.filter(blocked_reason="invalid_continuation_out").exists())
        assert len(pipeline.posts) == 1
        return
    pending_handoff = Dispatch.objects.filter(kind=DispatchKind.MANAGED, payload__checkpoint__has_key="handoff")
    pipeline.tick_until(pending_handoff.exists)
    dispatch = pending_handoff.get()
    handoff_upload = dispatch.payload["checkpoint"]["handoff"]["uploadId"]
    # Model a lease lost after uploading the frame and before persisting the checkpoint.
    dispatch.payload["checkpoint"] = {}
    dispatch.save(update_fields=["payload"])
    pipeline.tick_until(lambda: Task.objects.filter(pk=root.pk, state=TaskState.COMPLETED).exists())
    assert pipeline.polls == ["seedance-1"] * 3 + ["seedance-2"] * 3
    assert len(pipeline.posts) == len(pipeline.downloads) == 2
    shots = list(Shot.objects.order_by("number"))
    assert shots[1].video["handoff"]["source"] == shots[0].video["video"]
    assert shots[1].video["handoff"]["frameMs"] == 3960
    assert [shot.video["nativeAudio"] for shot in shots] == [{"hasDialogue": True}, {"hasDialogue": False}]
    for shot in shots:
        version = AssetVersion.objects.get(pk=shot.video["video"]["versionId"])
        assert pipeline.storage.objects[version.upload.object_key][0] == pipeline.generated
    next_image = pipeline.posts[1]["content"][1]
    assert next_image["role"] == "first_frame" and len(pipeline.posts[1]["content"]) == 2
    raw = b64decode(next_image["image_url"]["url"].removeprefix("data:image/png;base64,"))
    handoff = AssetVersion.objects.get(pk=shots[1].video["handoff"]["frame"]["versionId"])
    assert str(handoff.upload_id) == handoff_upload
    assert pipeline.storage.objects[handoff.upload.object_key][0] == raw
    with Image.open(BytesIO(raw)) as image:
        red, green, blue = image.getpixel((10, 10))
        assert red > 200 and green < 20 and blue < 20
    [edit] = Task.objects.filter(task_type="episode_edit")
    assert edit.input["shots"][1]["handoff"]["outMs"] == 4000
    assert all("sound" not in shot and "dialogue" not in shot and "nativeAudio" in shot for shot in edit.input["shots"])
    versions = api.get(f"/api/v1/projects/{project.pk}/tasks/{first.pk}/outputs").json()["versions"]
    assert versions[0]["adopted"] and versions[0]["contentType"] == "video/mp4"


@requires_ffmpeg
@pytest.mark.parametrize("self_check", [True, False])
def test_professional_storyboard_delivers_two_episodes(
    self_check, production_positions, settings, monkeypatch, tmp_path, django_user_model,
):
    pipeline = NativePipeline(settings, monkeypatch, auditions={"Mei": [audition_clip(200), audition_clip(450)]})
    pipeline.generated = generated_media(tmp_path)
    uniform = {**UNIFORM, "characterId": "mei"}
    raincoat = {**RAINCOAT, "characterId": "mei"}
    pipeline.agent.art = {**VISUAL, "assets": [SCENE, uniform]}
    pipeline.agent.revision["draft"] = {**pipeline.agent.revision["draft"], "characters": [
        role for role in pipeline.agent.revision["draft"]["characters"] if role["name"] == "Mei"
    ], "episodes": EPISODES}
    pipeline.full_pipeline = True
    settings.SEEDREAM_IMAGES = True
    settings.SEEDREAM_API_KEY = settings.SEEDANCE_API_KEY
    settings.IMAGE_FRAME_SIZE = {"width": 480, "height": 640}
    video_sessions = {}
    producer_checks = []
    agent_request = agent_workflows._request
    runs, receipts = {}, {}
    designs, designs_by_shot, sessions = [], {}, {}
    reviews = []
    failed_replay = False
    scripts = {
        1: ["Mei presses the intercom button.", "Mei: Wait!", "Still holding the button, Mei glances left."],
        2: ["In a yellow raincoat, Mei returns to the booth.", "Mei closes the booth door."],
    }
    shots = {
        1: [
            (scripts[1][0], uniform, "cut", [1, 2], [LINE]),
            (scripts[1][2], uniform, "continue", [3], []),
        ],
        2: [(line, raincoat, "cut", [number], []) for number, line in enumerate(scripts[2], 1)],
    }

    def agent(method, path, request, *, params=None, data=None):
        nonlocal failed_replay
        if request.name in ("series_story", "series_visual_plan"):
            return agent_request(method, path, request, params=params, data=data)
        if method == "GET":
            return runs[path.rsplit("/", 1)[-1]]

        scope = {key: data[key] for key in ("projectId", "taskId", "schemaVersion")}
        response = pipeline.agent.platform.get(f"/internal/v1/executions/{request.execution_id}/agent-context", scope)
        assert response.status_code == 200
        fixed = response.json()["fixedInput"]
        version = data["stepVersion"]
        role = data["role"]
        position = "quality_reviewer" if role in ("image_reviewer", "image_prompt_reviewer") else role
        assert data["agentId"] == production_positions[position]
        assert data["sessionName"].startswith(f"{request.task_id}/")
        episode, shot = fixed.get("episodeNumber"), fixed.get("shotNumber")
        receipt = data["executionId"], data["stepKey"]
        if receipt in receipts:
            prior, run_id = receipts[receipt]
            assert data == prior
            failed_replay = True
            return {"id": run_id}
        turn = 1
        if version == "episode-script-draft-v2":
            output = {"script": "\n\n".join(scripts[episode]), "nextEpisodeHandoff": ""}
        elif version == "episode-script-review-v3":
            output = APPROVED
        elif version == "episode-breakdown-v4":
            assert fixed["scriptParagraphs"] == [
                {"number": i, "text": line} for i, line in enumerate(scripts[episode], 1)
            ]
            output = {"shots": [{
                "sceneId": "station", "description": description, "estimatedDurationMs": 4000,
                "assetKeys": [asset["assetKey"]], "transition": transition, "sourceParagraphs": sources,
                "dialogue": dialogue, "sound": [CUE],
            } for description, asset, transition, sources, dialogue in shots[episode]],
                "assets": [raincoat] if episode == 2 else []}
        elif version.startswith("video-production-"):
            assert fixed["videoSelfCheck"] is self_check
            assert fixed["videoProducer"] == production_positions["video_producer"] == data["agentId"]
            assert pipeline.scheduler.reserve_provider_request(request.execution_id)
            calls = video_sessions.setdefault((episode, shot), [])
            calls.append(data["sessionName"])
            turn = len(calls)
            if (episode, shot) == (1, 2):
                assert fixed["handoffUploadId"] and not data.get("inputRefs")
            else:
                assert data["inputRefs"] == [fixed["firstFrame"]]
            if version == "video-production-plan-v1":
                assert turn == 1 and "videoReviewUploadId" not in fixed
                output = {"decision": "produce", "instructions": "Natural breathing."}
            else:
                assert self_check and version == "video-production-check-v1"
                assert data["preserveTurns"] == [turn - 1]
                preview = ExecutionUpload.objects.get(pk=fixed["videoReviewUploadId"], execution_id=request.execution_id)
                assert b"ftyp" in pipeline.storage.objects[preview.object_key][0][:12]
                assert fixed["durationMs"] == 4000
                output = {"decision": "pass"}
                if (episode, shot, turn) == (2, 2, 2):
                    output = {"decision": "repair", "instructions": "Steady camera.", "evidence": "Camera shakes."}
        elif version == "art-asset-prompt-v1":
            brief = json.loads(data["prompt"].split("\n", 1)[1])
            output = {"views": [{
                "view": view, "prompt": f"{fixed['asset']['assetKey']} {view}", "checks": [],
                "baseView": {"side": "front", "back": "front", "reverse": "overview"}.get(view, "none"),
            } for view in brief["views"]]}
        elif version == "asset-prompt-review-v2":
            output = {"decision": "pass", "issues": []}
        elif version == "image-production-check-v1":
            assert fixed["imageProductionAgentId"] == production_positions["image_producer"] == data["agentId"]
            candidate = ExecutionUpload.objects.get(pk=fixed["candidateUploadId"], execution_id=request.execution_id)
            with Image.open(BytesIO(pipeline.storage.objects[candidate.object_key][0])) as pixels:
                if shot:
                    assert pixels.size == (480, 640)
            producer_checks.append((episode, shot, data["sessionName"], str(candidate.pk)))
            # A self-check flag does not authorize or prevent adoption. Independent review decides.
            output = {"outcome": "uncertain", "findings": ["Check the actual pixels."]}
        elif version == "shot-design-v1":
            repair = data["stepKey"] == "shot-design.1"
            turn = 2 if repair else 1
            identity = fixed["shotDesignContext"]["identity"]
            starts = sessions.setdefault((episode, shot), data["sessionName"])
            assert starts == data["sessionName"]
            assert identity["characterIds"] == ["mei"] and identity["estimatedDurationMs"] == 4000
            assert identity["sceneId"] == "station"
            source_numbers = shots[episode][shot - 1][3]
            assert identity["scriptParagraphs"] == [
                {"number": i, "text": scripts[episode][i - 1]} for i in source_numbers
            ]
            assert "shotImageAgents" not in fixed
            assert data.get("preserveTurns") == ([1] if repair else None)
            if repair:
                assert "Show the hand." in data["prompt"]
            view = "side" if episode == 1 else "back"
            refs = [{key: ref[key] for key in ("assetKey", "versionId")} | {"view": view}
                    for ref in data["inputRefs"] if ref["kind"] == "character"]
            assert [ref["assetKey"] for ref in refs] == [shots[episode][shot - 1][1]["assetKey"]]
            output = {
                "prompt": f"Opening pose {episode}.{shot}, draft {turn}.", "shotSize": "Close-up",
                "cameraAngle": "Eye level", "blocking": "Mei faces the booth", "action": fixed["shot"]["description"],
                "expression": "Alert", "background": "Station booth", "lightingMood": "Cool dusk",
                "cameraMovement": "Hold position", "videoPrompt": f"Motion {episode}.{shot}, draft {turn}.",
                "continuityIn": "Mei keeps her hand on the button." if fixed["shot"]["transition"] == "continue"
                                else "Mei is at the booth.",
                "continuityOut": "Mei remains facing the booth.",
                "references": [] if fixed["shot"]["transition"] == "continue" else refs,
            }
            designs.append((episode, shot, turn, output))
            designs_by_shot[episode, shot] = output
        else:
            assert version in ("global-image-review-v2", "shot-image-review-v1")
            output = {"decision": "pass", "issues": []}
            if version == "shot-image-review-v1":
                assert data["agentId"] == production_positions["quality_reviewer"]
                reviews.append((episode, shot))
                if (episode, shot) == (1, 1) and data["stepKey"] == "image-review.0":
                    output = {"decision": "revise", "issues": [{
                        "view": "frame", "location": "Counter", "evidence": "Hand hidden", "acceptance": "Show the hand.",
                    }]}

        run_id = str(uuid4())
        runs[run_id] = {"status": "succeeded", "turnNo": turn, "result": {"schemaVersion": version, "data": output}}
        receipts[receipt] = data, run_id
        if version == "shot-design-v1" and (episode, shot, turn) == (1, 1, 1):
            raise DeliveryError("agent_workflow_transport_failed")
        return {"id": run_id}

    images = []
    jpeg = BytesIO()
    Image.new("RGB", (320, 320), "blue").save(jpeg, format="JPEG")

    def stream(method, url, **kwargs):
        if url != SEEDREAM_URL:
            return pipeline.download(method, url, **kwargs)
        images.append(kwargs["json"])
        return nullcontext(httpx.Response(200, json={"data": [{"b64_json": b64encode(jpeg.getvalue()).decode()}]}))

    monkeypatch.setattr(agent_workflows, "_request", agent)
    monkeypatch.setattr(httpx, "stream", stream)
    settings.VIDEO_SELF_CHECK = self_check
    project, root = create_project(IDEA)
    assert root.input["videoSelfCheck"] is self_check
    settings.VIDEO_SELF_CHECK = not self_check
    assert not pipeline.worker.tick() and not pipeline.posts
    pipeline.scheduler.set_enabled(project.pk, True)
    pipeline.tick_until(lambda: AssetVersion.objects.filter(asset__kind="audio").count() == 2)
    pipeline.scheduler.set_enabled(project.pk, False)
    assert not pipeline.posts
    pipeline.scheduler.set_enabled(project.pk, True)
    voice = Task.objects.get(task_type="character_voice")
    candidate = AssetVersion.objects.get(upload__execution=voice.current_execution, upload__slot__startswith="audition-2-")
    api = APIClient()
    api.force_login(django_user_model.objects.create_user(username="producer"))
    assert api.post(f"/api/v1/projects/{project.pk}/tasks/{voice.pk}/character-voice", {
        "executionId": str(voice.current_execution_id), "versionId": str(candidate.pk),
    }, format="json").status_code == 204

    pipeline.tick_until(lambda: Task.objects.filter(pk=root.pk, state=TaskState.COMPLETED).exists())
    assert failed_replay and len(set(sessions.values())) == len(sessions) == 4
    assert sorted(reviews) == [(1, 1), (1, 1), (2, 1), (2, 2)]
    assert sorted((episode, shot, turn) for episode, shot, turn, _ in designs) == [
        (1, 1, 1), (1, 1, 2), (1, 2, 1), (2, 1, 1), (2, 2, 1),
    ]
    assert not Dispatch.objects.filter(execution__task__schedule_id=project.pk, kind=DispatchKind.WORKFLOW).exists()

    shots_in_db = list(Shot.objects.order_by("episode__number", "number"))
    assert [shot.spec["description"] for shot in shots_in_db] == [row[0] for rows in shots.values() for row in rows]
    assert [shot.spec["dialogue"] for shot in shots_in_db] == [[LINE], [], [], []]
    assert [episode.script for episode in project.episodes.all()] == ["\n\n".join(text) for text in scripts.values()]
    assert len(pipeline.posts) == VideoSubmission.objects.count() == (5 if self_check else 4)
    assert len(set(name for calls in video_sessions.values() for name in calls)) == len(video_sessions) == 4
    assert sorted(map(len, video_sessions.values())) == ([2, 2, 2, 3] if self_check else [1, 1, 1, 1])
    assert all("base64" not in str(record.parameters) for record in VideoSubmission.objects.all())
    adopted = AssetVersion.objects.get(pk=shots_in_db[-1].video["video"]["versionId"])
    report = adopted.upload.execution.task.output["videoProduction"]
    assert report["start"] == shots_in_db[-1].image
    if self_check:
        assert adopted.upload.slot == "repair"
        original, revision = report["candidates"]
        assert [original["selfCheck"]["decision"], revision["selfCheck"]["decision"]] == ["repair", "pass"]
        assert original["cost"] is None and revision["uploadId"] == str(adopted.upload_id)
        assert revision["cost"] == {"amountMinor": 120, "currency": "CNY"}
        assert revision["usage"] == {"total_tokens": 200}
        assert "Natural breathing." in revision["parameters"]["prompt"]
        assert "Steady camera." in revision["parameters"]["prompt"]
        assert not AssetVersion.objects.filter(upload__execution=adopted.upload.execution, upload__slot="main").exists()
    else:
        assert not ExecutionUpload.objects.filter(slot__endswith="-preview").exists()
        for video in Task.objects.filter(task_type="shot_video"):
            [candidate] = video.output["videoProduction"]["candidates"]
            assert candidate["slot"] == "main" and "reviewUploadId" not in candidate
            assert candidate["selfCheck"] == {"decision": "skipped"}
            assert candidate["cost"] is None and "Natural breathing." in candidate["parameters"]["prompt"]
            version = AssetVersion.objects.get(pk=video.output["video"]["versionId"])
            assert str(version.upload_id) == candidate["uploadId"]
    [spoken] = [post for post in pipeline.posts if LINE["text"] in post["content"][0]["text"]]
    assert reference_frequency(spoken["content"][2]) == pytest.approx(450, abs=2)
    for shot in shots_in_db:
        key = shot.episode.number, shot.number
        design = designs_by_shot[key]
        matches = [post for post in pipeline.posts if design["videoPrompt"] in post["content"][0]["text"]]
        assert "Natural breathing." in matches[0]["content"][0]["text"]
        if self_check and key == (2, 2):
            first_post = matches.pop(0)
            assert first_post["content"][1:] == matches[0]["content"][1:]
            assert "Steady camera." in matches[0]["content"][0]["text"]
        [post] = matches
        assert shot.spec["description"] in post["content"][0]["text"]
        assert design["continuityIn"] in post["content"][0]["text"]
        if shot.spec["transition"] == "continue":
            handoff = shot.video["handoff"]
            assert handoff["source"] == shots_in_db[0].video["video"]
            assert handoff["outMs"] == 4000 and handoff["frameMs"] == 3960 and shot.image is None
            frame = AssetVersion.objects.get(pk=handoff["frame"]["versionId"])
            assert post["content"][1]["role"] == "first_frame"
            raw = b64decode(post["content"][1]["image_url"]["url"].removeprefix("data:image/png;base64,"))
            assert pipeline.storage.objects[frame.upload.object_key][0] == raw
            with Image.open(BytesIO(raw)) as pixels:
                assert pixels.getpixel((10, 10))[0] > 200
            continue
        [request] = [request for request in images if design["prompt"] in request["prompt"]]
        adopted_frame = AssetVersion.objects.get(pk=shot.image["versionId"])
        first_bytes = b64decode(post["content"][1]["image_url"]["url"].split(",", 1)[1])
        assert first_bytes == pipeline.storage.objects[adopted_frame.upload.object_key][0]
        [ref] = design["references"]
        version = AssetVersion.objects.get(pk=ref["versionId"], asset__asset_key=ref["assetKey"])
        assert version.asset.asset_key == ("mei-uniform" if key[0] == 1 else "mei-raincoat")
        assert ref["view"] == ("side" if key[0] == 1 else "back")
        with Image.open(BytesIO(b64decode(request["image"][0].split(",", 1)[1]))) as actual, Image.open(
            BytesIO(pipeline.storage.objects[version.upload.object_key][0])
        ) as sheet:
            width = sheet.width // 3
            left = width * {"side": 1, "back": 2}[ref["view"]]
            assert actual.tobytes() == sheet.crop((left, 0, left + width, sheet.height)).tobytes()

    [repair] = [request for request in images if "Opening pose 1.1, draft 2." in request["prompt"]]
    assert "最后一张参考图是需要修正的上一版候选" in repair["prompt"]
    assert len(repair["image"]) == 2
    assert sum("Opening pose" in request["prompt"] for request in images) == 4
    assert len([shot for shot in shots_in_db if shot.image]) == 3
    assert sorted((episode, shot) for episode, shot, _, _ in producer_checks if shot) == sorted(reviews)
    first, repaired = [call for call in producer_checks if call[:2] == (1, 1)]
    assert first[2] == repaired[2] and first[3] != repaired[3]
    image_tasks = list(Task.objects.filter(task_type="shot_image").order_by("input__episodeNumber", "input__shotNumber"))
    report = image_tasks[0].output["imageProduction"]
    initial, repaired_image = report["images"]
    assert initial["operation"] == "generate" and repaired_image["operation"] == "repair"
    assert repaired_image["references"][-1]["uploadId"] == initial["uploadId"]
    assert repaired_image["references"][0] == initial["references"][0]
    assert repaired_image["references"][0]["assetKey"] == uniform["assetKey"]
    assert repaired_image["shotId"] == image_tasks[0].output["design"]["shotId"]
    assert (repaired_image["width"], repaired_image["height"]) == (480, 640)
    assert (repaired_image["source"]["width"], repaired_image["source"]["height"]) == (320, 320)
    assert repaired_image["formatting"] == "center_crop_resize" and repaired_image["modelVersion"]
    assert repaired_image["cost"] is None and repaired_image["modelVersionSource"] == "request"
    assert [row["review"]["decision"] for row in report["candidates"]] == ["revise", "pass"]
    assert all(row["consistencyCheck"]["outcome"] == "uncertain" for row in report["candidates"])
    version = AssetVersion.objects.get(pk=image_tasks[0].output["image"]["versionId"])
    assert str(version.upload_id) == repaired_image["uploadId"]
    assert not AssetVersion.objects.filter(upload_id=initial["uploadId"]).exists()
    assert "imageProduction" not in image_tasks[1].output
    for task in Task.objects.filter(task_type="character_asset"):
        views = task.output["imageProduction"]["images"]
        assert [view["view"] for view in views] == ["front", "side", "back"]
        assert views[1]["references"][-1]["uploadId"] == views[2]["references"][-1]["uploadId"] == views[0]["uploadId"]
        assert all(view["assetKey"] == task.input["asset"]["assetKey"] and "shotId" not in view for view in views)
    root.refresh_from_db()
    assert root.output["episodes"] == [
        {"episodeNumber": episode.number, "deliveries": episode.deliveries} for episode in project.episodes.all()
    ]
    for episode in project.episodes.all():
        assert set(episode.deliveries) == {"video", "subtitles", "timeline"}
        files = {}
        for slot, ref in episode.deliveries.items():
            version = AssetVersion.objects.get(pk=ref["versionId"])
            files[slot] = pipeline.storage.objects[version.upload.object_key][0]
        timeline = json.loads(files["timeline"])
        assert timeline["durationMs"] == 8000 and timeline["captionTiming"] == "shot"
        assert [item["source"] for item in timeline["clips"]] == [shot.video["video"] for shot in episode.shots.all()]
        assert [item["startMs"] for item in timeline["clips"]] == [0, 4000]
        captions = files["subtitles"].decode()
        if episode.number == 1:
            assert "00:00:00.000 --> 00:00:04.000" in captions and LINE["text"] in captions
        else:
            assert captions == "WEBVTT\n\n"
        output = tmp_path / f"episode-{episode.number}.mp4"
        output.write_bytes(files["video"])
        subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-i", str(output), "-map", "0:v:0", "-map", "0:a:0",
                        "-f", "null", "-"], check=True, timeout=15)
        probe = subprocess.check_output(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(output)])
        video, audio = json.loads(probe)["streams"]
        assert video["codec_name"] == "h264" and audio["codec_name"] == "aac"
        assert abs(float(video["duration"]) - 8) < 0.05 and abs(float(audio["duration"]) - 8) < 0.05
    episodes = api.get(f"/api/v1/projects/{project.pk}/episodes").json()["results"]
    assert len(episodes) == 2 and all(episode["state"] == "completed" and episode["delivered"] for episode in episodes)


@requires_ffmpeg
@pytest.mark.parametrize("picture_start,sound_start,delay_ms", [(0, 0.5, 0), (0.4, 0, 900)])
def test_rough_cut_keeps_audio_offset_from_first_picture(
    picture_start, sound_start, delay_ms, settings, monkeypatch, tmp_path,
):
    pipeline = NativePipeline(settings, monkeypatch)
    source = tmp_path / "offset.mp4"
    # Both sources have their first tone 500 ms after the first picture.
    subprocess.run([
        "ffmpeg", "-v", "error", "-itsoffset", str(picture_start), "-f", "lavfi",
        "-i", "color=c=red:s=320x320:r=25:d=4",
        "-f", "lavfi", "-i", "sine=frequency=800:sample_rate=48000:duration=4",
        "-af", f"adelay={delay_ms},asetpts=PTS+{sound_start}/TB", "-vsync", "vfr", "-c:v", "libx264", "-c:a", "aac", str(source),
    ], check=True, timeout=15)
    pipeline.generated = source.read_bytes()
    project, root = create_project(IDEA)
    pipeline.scheduler.set_enabled(project.pk, True)
    pipeline.tick_until(lambda: Task.objects.filter(pk=root.pk, state=TaskState.COMPLETED).exists())
    ref = project.episodes.get().deliveries["video"]
    output = tmp_path / "episode.mp4"
    output.write_bytes(pipeline.storage.objects[AssetVersion.objects.get(pk=ref["versionId"]).upload.object_key][0])
    pcm = subprocess.check_output([
        "ffmpeg", "-v", "error", "-i", str(output), "-map", "0:a:0", "-ac", "1", "-ar", "48000",
        "-f", "s16le", "pipe:1",
    ], timeout=15)
    onset = next(i for i, value in enumerate(array("h", pcm)) if abs(value) > 500)
    assert onset / 48000 == pytest.approx(0.5, abs=0.03)


@requires_ffmpeg
def test_rough_cut_resumes_partial_delivery_with_mixed_sources(settings, monkeypatch, tmp_path):
    from production import rough_cut

    pipeline = NativePipeline(settings, monkeypatch, cut=3155)
    pipeline.generated = generated_media(tmp_path)
    project, root = create_project(IDEA)
    pipeline.scheduler.set_enabled(project.pk, True)
    pipeline.tick_until(lambda: bool(pipeline.downloads))
    pipeline.scheduler.set_enabled(project.pk, False)
    assert not project.episodes.get().deliveries
    pipeline.generated = generated_media(tmp_path / "second", color="blue", size="320x480", rate=30)
    pipeline.scheduler.set_enabled(project.pk, True)

    upload = rough_cut._upload
    interrupted = False

    def drop_response(*args, **kwargs):
        nonlocal interrupted
        result = upload(*args, **kwargs)
        if not interrupted:
            interrupted = True
            raise DeliveryError("lost_after_first_upload")
        return result

    monkeypatch.setattr(rough_cut, "_upload", drop_response)
    pipeline.tick_until(lambda: interrupted)
    assert not project.episodes.get().deliveries
    monkeypatch.setattr(rough_cut, "_render", lambda *_: pytest.fail("Already rendered"))
    pipeline.tick_until(lambda: Task.objects.filter(pk=root.pk, state=TaskState.COMPLETED).exists())
    episode = project.episodes.get()
    assert len(pipeline.posts) == 2
    files = {slot: pipeline.storage.objects[AssetVersion.objects.get(pk=ref["versionId"]).upload.object_key][0]
             for slot, ref in episode.deliveries.items()}
    timeline = json.loads(files["timeline"])
    assert timeline["durationMs"] == 7155 and timeline["clips"][1]["startMs"] == 3155
    assert timeline["clips"][0]["sourceOutMs"] == 3155
    output = tmp_path / "cut.mp4"
    output.write_bytes(files["video"])
    video, audio = rough_cut._streams(output)
    assert (video["width"], video["height"]) == (320, 320)
    assert all(abs(float(stream["duration"]) - 7.155) < 0.05 for stream in (video, audio))
    for when, channel in (("3.0", 0), ("3.3", 2)):
        frame = subprocess.check_output([
            "ffmpeg", "-v", "error", "-ss", when, "-i", str(output), "-frames:v", "1",
            "-vf", "crop=2:2:160:160", "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1",
        ], timeout=15)
        assert frame[channel] > 200


def test_video_producer_routes_defects_and_limits_repair():
    plan = {"decision": "produce", "instructions": "Hold steady."}
    blocked = {"decision": "block", "owner": "image_producer", "evidence": "First frame has two clocks."}
    assert _producer_decision({}, {"plan": blocked}).error_code == "video_needs_image_producer"
    failed = _producer_decision({}, {
        "plan": plan, "attempt": 1, "check": {"decision": "repair", "evidence": "Camera shakes."},
    })
    assert failed.error_code == "video_repair_exhausted"


@requires_ffmpeg
@pytest.mark.parametrize("legacy", [False, True])
def test_resume_stored_video_uses_frozen_or_legacy_check_policy(legacy, settings, monkeypatch, tmp_path):
    settings.VIDEO_SELF_CHECK = False
    pipeline = NativePipeline(settings, monkeypatch)
    pipeline.generated = generated_media(tmp_path)
    project, root = create_project(IDEA)
    if legacy:
        del root.input["videoSelfCheck"]
        root.save(update_fields=["input"])
        assert create_project(IDEA, project_id=project.pk)[1].input == root.input
    pipeline.scheduler.set_enabled(project.pk, True)
    pending = Dispatch.objects.filter(payload__name="native_shot_video", delivered_at__isnull=True)
    pipeline.tick_until(pending.exists)
    dispatch = pending.get()
    execution = dispatch.execution
    assert dispatch.payload["input"]["videoSelfCheck"] is legacy
    if legacy:
        # A pre-upgrade dispatch and its execution snapshot have neither field.
        del dispatch.payload["input"]["videoSelfCheck"]
        del execution.snapshot["input"]["videoSelfCheck"]
        dispatch.save(update_fields=["payload"])
        execution.save(update_fields=["snapshot"])
    pipeline.tick_until(lambda: bool(pipeline.downloads))
    dispatch.refresh_from_db()
    scope = {"projectId": str(project.pk), "taskId": str(execution.task_id), "schemaVersion": "1"}
    context = pipeline.agent.platform.get(f"/internal/v1/executions/{execution.pk}/agent-context", scope)
    assert context.status_code == 200
    assert ("videoReviewUploadId" in context.json()["fixedInput"]) is legacy
    # Lose the checkpoint after upload. Resume by polling the same job and reusing its stored video.
    candidate = dispatch.payload["checkpoint"].pop("candidate")
    dispatch.save(update_fields=["payload"])
    pipeline.tick_until(lambda: Task.objects.filter(pk=root.pk, state=TaskState.COMPLETED).exists())
    assert len(pipeline.posts) == len(pipeline.downloads) == 1
    [saved] = execution.task.output["videoProduction"]["candidates"]
    assert saved["uploadId"] == candidate["uploadId"]
    assert saved["selfCheck"]["decision"] == ("pass" if legacy else "skipped")


def test_disabled_self_check_still_blocks_on_plan_defects(settings, monkeypatch):
    settings.VIDEO_SELF_CHECK = False
    monkeypatch.setattr("production.shot_video_workflow.which", lambda executable: executable)
    pipeline = NativePipeline(settings, monkeypatch)
    pipeline.video_plan = {"decision": "block", "owner": "image_producer", "evidence": "Duplicate clocks."}
    project, _ = create_project(IDEA)
    pipeline.scheduler.set_enabled(project.pk, True)
    pipeline.tick_until(lambda: Task.objects.filter(blocked_reason="video_needs_image_producer").exists())
    assert not pipeline.posts and not VideoSubmission.objects.exists()


@pytest.mark.parametrize("problem", ["unknown", "missing_voice", "silent", "short", "failed"])
def test_provider_safety_and_recovery(problem, settings, monkeypatch, tmp_path):
    settings.VIDEO_SELF_CHECK = False
    if problem in ("silent", "short") and (not shutil.which("ffmpeg") or not shutil.which("ffprobe")):
        pytest.skip("This media integration requires FFmpeg and FFprobe.")
    if problem in ("unknown", "failed"):
        monkeypatch.setattr("production.shot_video_workflow.which", lambda executable: executable)
    pipeline = NativePipeline(settings, monkeypatch, response=problem,
                              dialogue=[LINE] if problem == "missing_voice" else [])
    if problem == "silent":
        pipeline.generated = generated_media(tmp_path, with_audio=False)
    if problem == "short":
        pipeline.generated = generated_media(tmp_path, duration=3)
    project, root = create_project(IDEA)
    pipeline.scheduler.set_enabled(project.pk, True)
    pipeline.tick_until(lambda: Task.objects.exclude(blocked_reason="").exists())
    [failed] = Task.objects.exclude(blocked_reason="").select_related("current_execution")
    if problem == "missing_voice":
        assert failed.blocked_reason == "native_voice_missing" and pipeline.posts == []
        return
    assert failed.blocked_reason == PROVIDER_CHECK and len(pipeline.posts) == 1
    execution = failed.current_execution
    assert execution.result["error_code"] == {
        "unknown": "seedance_submit_unknown", "silent": "seedance_video_missing_audio", "failed": "seedance_failed",
        "short": "seedance_video_duration_mismatch",
    }[problem]
    assert execution.provider_requests_reserved
    assert not AssetVersion.objects.filter(asset__kind="video").exists()
    for _ in range(5):
        pipeline.worker.tick()
    assert len(pipeline.posts) == 1
    if problem in ("silent", "short", "failed"):
        assert execution.provider_jobs == {"seedance-video": {"provider": "seedance", "job_id": "seedance-1"}}
    if problem == "failed":
        assert pipeline.downloads == []
    if problem == "silent":
        pipeline.scheduler.confirm_provider_jobs_inactive(execution.pk, jobs=execution.provider_jobs)
        pipeline.scheduler.retry(project.pk, failed.pk)
        pipeline.generated = generated_media(tmp_path / "retry")
        pipeline.tick_until(lambda: Task.objects.filter(pk=root.pk, state=TaskState.COMPLETED).exists())
        assert len(pipeline.posts) == 2
