"""Submit and recover a Seedance 2.5 shot in the platform Worker."""

import json
import re
import subprocess
import wave
from base64 import b64encode
from contextlib import closing
from decimal import Decimal, InvalidOperation
from io import BytesIO
from math import ceil
from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from uuid import uuid5

import httpx
from botocore.exceptions import BotoCoreError, ClientError
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from contracts.agent_platform_v1 import MAX_REVIEW_IMAGE_BYTES
from contracts.production_v1 import production_asset_key, valid_native_video_frame_size
from media.models import AssetVersion, ExecutionUpload
from media.storage import StorageUnavailable, UploadConflict, storage_client
from media.uploads import authorize_upload
from scheduler.locks import decision_lock
from scheduler.models import Execution
from scheduler.tasks import Completed, Failed
from scheduler.worker import DeliveryError, configured_scheduler

from .character_voice import MAX_PREVIEW_BYTES
from .global_visual_workflow import advance_image_agent, read_upload_image
from .models import VideoSubmission


TASKS_URL = "https://ark.cn-beijing.volces.com/api/v3/contents/generations/tasks"
STEP = "seedance-video"
PROVIDER = "seedance"
MAX_VIDEO_BYTES = 200_000_000
MAX_REQUEST_BYTES = 64_000_000
MAX_TARGET_MS = 30_000
VIDEO_TYPE = "video/mp4"
VOICE_FORMATS = {"audio/mpeg": "mp3", "audio/wav": "wav"}


def _reference(execution, ref, kind):
    version = AssetVersion.objects.select_related("upload").filter(
        pk=ref["versionId"], asset__project_id=execution.task.schedule_id,
        asset__asset_key=ref["assetKey"], asset__kind=kind,
    ).first()
    if version is None or ref["kind"] != kind:
        raise DeliveryError("native_video_invalid_reference", retryable=False)
    return version


def _copy_private(upload, destination, limit):
    if not 0 < upload.size_bytes <= limit:
        raise DeliveryError("native_video_invalid_reference", retryable=False)
    try:
        with closing(storage_client()) as client:
            result = client.get_object(Bucket=upload.bucket, Key=upload.object_key)
            with closing(result["Body"]) as body, destination.open("wb") as target:
                if result.get("ContentType") != upload.content_type or result.get("ContentLength") != upload.size_bytes:
                    raise DeliveryError("native_video_invalid_reference", retryable=False)
                remaining = upload.size_bytes
                while block := body.read(min(remaining + 1, 1024 * 1024)):
                    remaining -= len(block)
                    if remaining < 0:
                        break
                    target.write(block)
                if remaining:
                    raise DeliveryError("native_video_invalid_reference", retryable=False)
    except (StorageUnavailable, BotoCoreError, ClientError) as exc:
        raise DeliveryError("native_video_storage_unavailable") from exc


def _ffmpeg(argv, error, *, timeout=15):
    try:
        result = subprocess.run(argv, check=True, capture_output=True, timeout=timeout)
    except FileNotFoundError as exc:
        raise DeliveryError("native_video_ffmpeg_unavailable", retryable=False) from exc
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as exc:
        raise DeliveryError(error, retryable=False) from exc
    return result.stdout


def _selected_voice(execution, voice, directory):
    ref = voice["asset"]
    speaker = voice["speaker"]
    expected = f"production:voice:{uuid5(execution.task.schedule_id, speaker)}"
    version = _reference(execution, ref, "audio")
    if ref["assetKey"] != expected or not version.charactervoicedecision_set.filter(
        execution_id=version.upload.execution_id, execution__task__task_type="character_voice",
        execution__task__schedule_id=execution.task.schedule_id, execution__snapshot__input__asset__title=speaker,
    ).exists():
        raise DeliveryError("native_video_unadopted_voice", retryable=False)

    source_format = VOICE_FORMATS.get(version.upload.content_type)
    if source_format is None:
        raise DeliveryError("native_video_invalid_voice", retryable=False)
    source = directory / "audition"
    _copy_private(version.upload, source, MAX_PREVIEW_BYTES)
    audio = _ffmpeg([
        "ffmpeg", "-v", "error", "-xerror", "-nostdin", "-protocol_whitelist", "file,pipe",
        "-f", source_format, "-i", str(source), "-map", "0:a:0",
        "-af", "silenceremove=start_periods=1:start_duration=0.1:start_threshold=-45dB",
        "-t", "3", "-ac", "1", "-ar", "24000", "-c:a", "pcm_s16le", "-f", "s16le", "pipe:1",
    ], "native_video_invalid_voice")
    if not 2 * 24000 * 2 <= len(audio) <= 3 * 24000 * 2:
        raise DeliveryError("native_video_invalid_voice_duration", retryable=False)
    buffer = BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
        wav.writeframes(audio)
    return _data_url("audio/wav", buffer.getvalue())


def _upload(execution, slot, data, size, content_type, *, metadata=None):
    try:
        grant = authorize_upload(execution, slot=slot, size_bytes=size, content_type=content_type)
        upload = execution.uploads.get(pk=grant["uploadId"])
        with closing(storage_client()) as client:
            client.put_object(
                Bucket=upload.bucket, Key=upload.object_key, Body=data, ContentLength=size,
                ContentType=content_type, IfNoneMatch="*", Metadata=metadata or {},
            )
    except UploadConflict as exc:
        raise DeliveryError("native_video_upload_conflict", retryable=False) from exc
    except ClientError as exc:
        if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 412:
            raise DeliveryError("native_video_storage_unavailable") from exc
        # The execution owns this immutable slot. Another lease may have stored the same provider result.
    except (StorageUnavailable, BotoCoreError) as exc:
        raise DeliveryError("native_video_storage_unavailable") from exc
    return str(upload.pk)


def _handoff(execution, continuation, directory):
    out = continuation["outMs"]
    version_id = continuation["source"]["versionId"]
    if existing := _stored_object(execution, "handoff", "image/png"):
        upload_id, metadata = existing
        frame = metadata.get("frame-ms", "")
        if (metadata.get("source-version") != version_id or metadata.get("out-ms") != str(out)
                or not frame.isdecimal() or int(frame) >= out):
            raise DeliveryError("native_video_upload_conflict", retryable=False)
        return {"uploadId": upload_id, "frameMs": int(frame), "outMs": out}

    source = _reference(execution, continuation["source"], "video").upload
    if source.content_type != VIDEO_TYPE:
        raise DeliveryError("native_video_invalid_handoff", retryable=False)
    source_file = directory / "prior.mp4"
    _copy_private(source, source_file, MAX_VIDEO_BYTES)
    frames = _ffmpeg([
        "ffprobe", "-v", "error", "-protocol_whitelist", "file", "-f", "mov", "-select_streams", "v:0",
        "-show_frames", "-show_entries", "frame=best_effort_timestamp_time", "-of", "json", str(source_file),
    ], "native_video_invalid_handoff")
    try:
        pts = [Decimal(frame["best_effort_timestamp_time"]) for frame in json.loads(frames)["frames"]]
        frame_ms, index = max((time * 1000 - pts[0] * 1000, n) for n, time in enumerate(pts)
                              if (time - pts[0]) * 1000 < out)
    except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
        raise DeliveryError("native_video_invalid_handoff", retryable=False) from exc
    image = _ffmpeg([
        "ffmpeg", "-v", "error", "-xerror", "-nostdin", "-protocol_whitelist", "file,pipe", "-f", "mov",
        "-i", str(source_file), "-map", "0:v:0", "-vf", f"select=eq(n\\,{index})",
        "-frames:v", "1", "-c:v", "png", "-f", "image2pipe", "pipe:1",
    ], "native_video_invalid_handoff")
    if not image:
        raise DeliveryError("native_video_invalid_handoff", retryable=False)
    frame = int(frame_ms)
    upload_id = _upload(execution, "handoff", image, len(image), "image/png", metadata={
        "source-version": version_id, "frame-ms": str(frame), "out-ms": str(out),
    })
    return {"uploadId": upload_id, "frameMs": frame, "outMs": out}


def _data_url(content_type, data):
    return f"data:{content_type};base64,{b64encode(data).decode('ascii')}"


def _image_reference(upload, role):
    data, image = read_upload_image(upload)
    if not valid_native_video_frame_size(*image.size):
        raise DeliveryError("native_video_invalid_image_dimensions", retryable=False)
    return {"type": "image_url", "role": role, "image_url": {"url": _data_url(upload.content_type, data)}}


def _body(execution, inputs, checkpoint, directory):
    handoff = checkpoint.get("handoff")
    first = (execution.uploads.get(pk=handoff["uploadId"]) if handoff else
             _reference(execution, inputs["firstFrame"], "image").upload)
    voices = inputs["voices"]
    first_role = "reference_image" if voices else "first_frame"
    content = [_image_reference(first, first_role)]
    if inputs["lastFrame"]:
        last = _reference(execution, inputs["lastFrame"], "image").upload
        content.append(_image_reference(last, "reference_image" if voices else "last_frame"))

    def dump(value):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

    prompt = [
        "按固定分镜要求生成单个带原声的 MP4 镜头，依次呈现指定动作。不要新增台词、字幕或背景音乐。",
        "全剧视觉规范：" + inputs["visualGuide"],
        "分镜画面要求：" + inputs["description"],
        "分镜结构化对白（按数组顺序逐句说，保持指定说话人、原文和发声方式）："
        + dump(inputs["dialogue"]),
        "分镜音效要求：" + dump(inputs["sound"]),
        "lip_sync 表示画内说话并与口型同步；voiceover 表示画外旁白；in_world 表示场景内声源。",
    ]
    if design := inputs.get("shotDesign"):
        prompt.extend((
            "分镜导演的运动及表演设计（服从上述固定对白、音效和目标时长）：" + design["videoPrompt"],
            "承接要求：" + design["continuityIn"],
            "结束状态与下镜衔接：" + design["continuityOut"],
        ))
    if plan := checkpoint.get("plan"):
        prompt.append("视频制作执行要求（保留固定分镜、动作与台词）：" + plan["instructions"])
    if repair := checkpoint.get("repair"):
        prompt.append("只修正下列生成缺陷，其余执行要求保持不变。冲突处以本次修正为准：" + repair["instructions"])
    if not inputs["dialogue"]:
        prompt.append("本镜没有对白。")
    if handoff:
        prompt.append("首图是上一镜实际保留的最后一帧。从该画面直接延续动作和机位。")
    if voices:
        prompt.append("用 @图片1 作为开场画面。" + ("用 @图片2 作为结束画面。" if inputs["lastFrame"] else ""))
        prompt.append("下列试听只用于对应人物的音色。禁止交换角色音色或复述试听里的台词。")
    for index, voice in enumerate(voices, 1):
        audio = _selected_voice(execution, voice, directory)
        content.append({"type": "audio_url", "role": "reference_audio", "audio_url": {"url": audio}})
        prompt.append(f"人物 {dump(voice['speaker'])} 的所有台词只使用 @音频{index} 的音色。")

    body = {
        "model": inputs["nativeVideoModel"], "content": [{"type": "text", "text": "\n".join(prompt)}, *content],
        "generate_audio": True, "output_format": "mp4", "ratio": "adaptive", "resolution": "720p",
        "duration": max(4, ceil(inputs["targetDurationMs"] / 1000)), "execution_expires_after": 3600, "watermark": False,
    }
    if voices:
        body["omni_reference_task_type"] = "reference"
    encoded = dump(body).encode()
    if len(encoded) > MAX_REQUEST_BYTES:
        raise DeliveryError("native_video_request_too_large", retryable=False)
    return encoded


def _ark(request, method, *, job_id=None, body=None):
    remaining = (request.deadline_at - timezone.now()).total_seconds()
    if remaining <= 0:
        raise DeliveryError("native_video_deadline_elapsed", retryable=False)
    url = f"{TASKS_URL}/{job_id}" if job_id else TASKS_URL
    try:
        response = httpx.request(
            method, url, content=body, timeout=min(10, remaining), trust_env=False,
            headers={"Authorization": f"Bearer {settings.SEEDANCE_API_KEY}", "Content-Type": "application/json"},
        )
    except (httpx.HTTPError, ValueError) as exc:
        raise DeliveryError("seedance_submit_unknown" if method == "POST" else "seedance_poll_unavailable",
                            retryable=method == "GET") from exc
    if response.status_code not in (200, 201):
        retry = method == "GET" and (response.status_code in (408, 429) or response.status_code >= 500)
        raise DeliveryError(f"seedance_{method.lower()}_http_{response.status_code}", retryable=retry)
    try:
        result = response.json()
        response_id = result["id"]
        if not isinstance(response_id, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,299}", response_id):
            raise ValueError
        if job_id is not None and job_id != response_id:
            raise ValueError
    except (KeyError, ValueError, TypeError) as exc:
        raise DeliveryError("seedance_invalid_response", retryable=False) from exc
    return result


def _download(url, destination):
    if not isinstance(url, str):
        raise DeliveryError("seedance_invalid_video_url", retryable=False)
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if (parts.scheme != "https" or parts.username or parts.password or parts.fragment or parts.port not in (None, 443)
                or not any(host == entry or host.endswith("." + entry) for entry in settings.SEEDANCE_RESULT_HOSTS)):
            raise ValueError
    except ValueError as exc:
        raise DeliveryError("seedance_invalid_video_url", retryable=False) from exc
    size = 0
    try:
        with httpx.stream("GET", url, timeout=10, trust_env=False) as response, destination.open("wb") as output:
            response.raise_for_status()
            for chunk in response.iter_bytes(1024 * 1024):
                size += len(chunk)
                if size > MAX_VIDEO_BYTES:
                    raise DeliveryError("seedance_video_too_large", retryable=False)
                output.write(chunk)
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        raise DeliveryError("seedance_download_failed", retryable=status in (408, 429) or status >= 500) from exc
    except httpx.HTTPError as exc:
        raise DeliveryError("seedance_download_failed") from exc
    if not size:
        raise DeliveryError("seedance_empty_video", retryable=False)
    return size


def _duration(path):
    probe = _ffmpeg([
        "ffprobe", "-v", "error", "-protocol_whitelist", "file", "-f", "mov", "-show_streams",
        "-show_entries", "format_tags=major_brand:stream=duration,codec_type,codec_name",
        "-of", "json", str(path),
    ], "seedance_invalid_video")
    try:
        info = json.loads(probe)
        if info["format"]["tags"]["major_brand"].strip() not in {"isom", "iso2", "iso4", "iso5", "iso6", "avc1", "mp41", "mp42"}:
            raise ValueError
        streams = info["streams"]
        if not any(s["codec_type"] == "audio" and s["codec_name"] in {"aac", "mp3"}
                   and Decimal(s.get("duration", 0)) > 0 for s in streams):
            raise DeliveryError("seedance_video_missing_audio", retryable=False)
        stream = next(s for s in streams if s["codec_type"] == "video" and s["codec_name"] in {"h264", "hevc"})
        return int(Decimal(stream["duration"]) * 1000)
    except (KeyError, TypeError, ValueError, OverflowError, InvalidOperation, StopIteration) as exc:
        raise DeliveryError("seedance_invalid_video", retryable=False) from exc


def _stored_object(execution, slot, mime):
    upload = execution.uploads.filter(slot=slot).first()
    if upload is None:
        return None
    try:
        with closing(storage_client()) as client:
            info = client.head_object(Bucket=upload.bucket, Key=upload.object_key)
    except ClientError as exc:
        if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 404:
            return None
        raise DeliveryError("native_video_storage_unavailable") from exc
    except (StorageUnavailable, BotoCoreError) as exc:
        raise DeliveryError("native_video_storage_unavailable") from exc
    if info.get("ContentLength") != upload.size_bytes or info.get("ContentType") != mime:
        raise DeliveryError("native_video_upload_conflict", retryable=False)
    return str(upload.pk), info.get("Metadata", {})


def _candidate(execution, inputs, job_id, directory, url, slot):
    path = directory / "generated.mp4"
    if saved := _stored_object(execution, slot, VIDEO_TYPE):
        upload_id, metadata = saved
        duration = metadata.get("duration-ms", "")
        if metadata.get("seedance-job") != job_id or not duration.isdecimal():
            raise DeliveryError("native_video_upload_conflict", retryable=False)
        duration = int(duration)
    else:
        size = _download(url, path)
        duration = _duration(path)
        if not inputs["targetDurationMs"] <= duration <= MAX_TARGET_MS:
            raise DeliveryError("seedance_video_duration_mismatch", retryable=False)
        with path.open("rb") as video:
            upload_id = _upload(execution, slot, video, size, VIDEO_TYPE,
                                metadata={"seedance-job": job_id, "duration-ms": str(duration)})

    candidate = {"slot": slot, "uploadId": upload_id, "durationMs": duration, "jobId": job_id}
    if inputs.get("videoProducer"):
        review_slot = slot + "-preview"
        if saved := _stored_object(execution, review_slot, VIDEO_TYPE):
            review_id, metadata = saved
            if metadata.get("source-upload") != upload_id:
                raise DeliveryError("native_video_upload_conflict", retryable=False)
        else:
            if not path.exists():
                _copy_private(execution.uploads.get(pk=upload_id), path, MAX_VIDEO_BYTES)
            preview = directory / "review.mp4"
            _ffmpeg([
                "ffmpeg", "-v", "error", "-nostdin", "-xerror", "-protocol_whitelist", "file",
                "-f", "mov", "-i", str(path), "-map", "0:v:0", "-map", "0:a:0",
                "-vf", "scale=480:480:force_original_aspect_ratio=decrease,pad=ceil(iw/2)*2:ceil(ih/2)*2",
                "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-b:v", "800k",
                "-maxrate", "1200k", "-bufsize", "1200k", "-c:a", "aac", "-b:a", "96k",
                "-t", str(duration / 1000), "-movflags", "+faststart", str(preview),
            ], "video_preview_failed")
            size = preview.stat().st_size
            if not 0 < size <= MAX_REVIEW_IMAGE_BYTES:
                raise DeliveryError("video_preview_too_large", retryable=False)
            with preview.open("rb") as data:
                review_id = _upload(execution, review_slot, data, size, VIDEO_TYPE, metadata={"source-upload": upload_id})
        candidate["reviewUploadId"] = review_id
    return candidate


def _output(inputs, checkpoint, candidate):
    episode, shot = inputs["episodeNumber"], inputs["shotNumber"]
    data = {"selectedSlot": candidate["slot"], "durationMs": candidate["durationMs"]}
    outputs = [{
        "slot": candidate["slot"], "assetKey": production_asset_key(episode, "video", shot_number=shot),
        "kind": "video", "title": f"第 {episode} 集第 {shot} 镜 · 原声视频", "uploadId": candidate["uploadId"],
    }]
    if handoff := checkpoint.get("handoff"):
        data["handoff"] = {key: handoff[key] for key in ("frameMs", "outMs")}
        outputs.append({
            "slot": "handoff", "assetKey": production_asset_key(episode, "handoff", shot_number=shot),
            "kind": "image", "title": f"第 {episode} 集第 {shot} 镜 · 交接帧", "uploadId": handoff["uploadId"],
        })
    return Completed({"data": data, "outputs": outputs})


def _producer_turn(request, inputs, checkpoint, agent_request, *, checking):
    attempt = checkpoint.get("attempt", 0)
    frames = [inputs[key] for key in ("firstFrame", "lastFrame") if inputs.get(key)]
    if checking:
        prompt = "检查这版实际带声视频，核对首帧、分镜表演、动作连续性、对白和声音。只有可定位的制作缺陷需要返工。"
        action = "check"
    else:
        prompt = "核对实际起始画面，按已批准的分镜和时长交付运动与声音的执行指令。"
        action = "plan"
    return advance_image_agent(
        request, checkpoint, agent_request, result_key=action, step_key=f"video-production.{attempt}.{action}",
        version=f"video-production-{action}-v1", role="video_producer", agent_id=inputs["videoProducer"],
        session_name=f"{request.task_id}/video", input_refs=frames, prompt=prompt,
        preserve=(checkpoint["planTurn"],) if checking else (), record_turn=True,
        failure=Failed("video_producer_failed", "视频制作未完成该镜的制作或自检。"),
    )


def _producer_decision(inputs, checkpoint):
    decision = checkpoint.get("check", checkpoint["plan"])
    if decision["decision"] == "block":
        owner = decision["owner"]
        return Failed(f"video_needs_{owner}", decision["evidence"])
    if decision["decision"] == "pass" and "candidate" in checkpoint:
        return _output(inputs, checkpoint, checkpoint["candidate"])
    if decision["decision"] == "repair":
        if checkpoint.get("attempt"):
            return Failed("video_repair_exhausted", decision["evidence"])
        return {
            **({"handoff": checkpoint["handoff"]} if "handoff" in checkpoint else {}),
            "attempt": 1, "previousCandidate": checkpoint["candidate"], "repair": decision,
            "plan": checkpoint["plan"],
            "planTurn": checkpoint["checkTurn"],
        }
    return Failed("invalid_video_production_decision")


@transaction.atomic
def _reserve_generation(scheduler, execution, step, body):
    # Agent calls on this execution also reserve provider requests. Fence each paid POST separately.
    if not scheduler.reserve_provider_request(execution.pk):
        raise DeliveryError("native_video_execution_inactive", retryable=False)
    payload = json.loads(body)
    content = payload.pop("content")
    payload["prompt"] = content[0]["text"]
    _, created = VideoSubmission.objects.get_or_create(
        execution=execution, step=step, defaults={"parameters": payload},
    )
    return created


def advance_native_shot_video(request, inputs, checkpoint, agent_request=None):
    if not settings.SEEDANCE_API_KEY:
        return Failed("seedance_not_configured", "请为 Worker 配置 STUDIO_SEEDANCE_API_KEY。")
    if not which("ffmpeg") or not which("ffprobe"):
        return Failed("native_video_ffmpeg_unavailable", "Worker 需要 FFmpeg 和 FFprobe。")
    if inputs["targetDurationMs"] > MAX_TARGET_MS:
        return Failed("native_video_shot_too_long", "Seedance 2.5 单镜最长 30 秒。")
    scheduler = configured_scheduler()
    with decision_lock(request.execution_id) as acquired:
        if not acquired:
            raise DeliveryError("native_video_other_worker_active")
        if not scheduler.workflow_is_current(request.execution_id):
            return Failed("native_video_execution_inactive")
        execution = Execution.objects.select_related("task").get(pk=request.execution_id)
        with TemporaryDirectory() as temp:
            directory = Path(temp)
            professional = bool(inputs.get("videoProducer"))
            if professional:
                if "continuation" in inputs and "handoff" not in checkpoint:
                    return {"handoff": _handoff(execution, inputs["continuation"], directory)}
                if "plan" not in checkpoint:
                    return _producer_turn(request, inputs, checkpoint, agent_request, checking=False)
                if checkpoint["plan"]["decision"] != "produce" or "check" in checkpoint:
                    decision = _producer_decision(inputs, checkpoint)
                    if isinstance(decision, Failed):
                        # A completed Agent turn rejected the work. All generation jobs have terminated.
                        scheduler.settle_provider_requests(execution.pk, jobs=execution.provider_jobs)
                    return decision
                if "candidate" in checkpoint:
                    return _producer_turn(request, inputs, checkpoint, agent_request, checking=True)
            step = STEP + "-repair" if checkpoint.get("attempt") else STEP
            slot = "repair" if checkpoint.get("attempt") else "main"
            if job := execution.provider_jobs.get(step):
                result = _ark(request, "GET", job_id=job["job_id"])
                status = result.get("status")
                if status in ("queued", "running"):
                    raise DeliveryError("seedance_pending")
                if status in ("failed", "cancelled", "expired"):
                    return Failed(f"seedance_{status}", "Seedance 作业已终止。")
                if (status != "succeeded" or result.get("model") != inputs["nativeVideoModel"]
                        or not isinstance(result.get("content"), dict)):
                    return Failed("seedance_invalid_response", "Seedance 未返回可用的视频结果。")
                candidate = _candidate(execution, inputs, job["job_id"], directory, result["content"].get("video_url"), slot)
                if professional:
                    cost = result.get("cost")
                    candidate["cost"] = None
                    if (isinstance(cost, dict) and type(cost.get("amountMinor")) is int and cost["amountMinor"] >= 0
                            and isinstance(cost.get("currency"), str) and re.fullmatch("[A-Z]{3}", cost["currency"])):
                        candidate["cost"] = {"amountMinor": cost["amountMinor"], "currency": cost["currency"]}
                    usage = result.get("usage")
                    if isinstance(usage, dict):
                        candidate["usage"] = {
                            key: usage[key] for key in ("completion_tokens", "total_tokens")
                            if type(usage.get(key)) is int and usage[key] >= 0
                        }
                    return {**checkpoint, "candidate": candidate}
                return _output(inputs, checkpoint, candidate)
            if not professional and execution.provider_requests_reserved:
                # Ark does not document idempotent submission. Never send a second POST for this reservation.
                return Failed("seedance_submit_unknown", "需要核查 Seedance 是否接单。")
            if "continuation" in inputs and "handoff" not in checkpoint:
                return {"handoff": _handoff(execution, inputs["continuation"], directory)}
            body = _body(execution, inputs, checkpoint, directory)
            if professional:
                if not _reserve_generation(scheduler, execution, step, body):
                    return Failed("seedance_submit_unknown", "需要核查 Seedance 是否接单。")
            elif not scheduler.reserve_provider_request(execution.pk):
                return Failed("native_video_execution_inactive")
            result = _ark(request, "POST", body=body)
            scheduler.register_provider_job(execution.pk, step, PROVIDER, result["id"], allow_failed_reconciliation=True)
            return checkpoint
