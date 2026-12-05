"""Generate audition clips and wait for a producer to select a character voice."""

from base64 import b64decode
from hashlib import sha256
from uuid import uuid5

import httpx
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from media.models import AssetVersion
from media.storage import StorageUnavailable, UploadConflict
from media.uploads import execution_upload_grant
from media.workflow_outputs import prepare_workflow_outputs
from scheduler.locks import decision_lock
from scheduler.models import Execution, ExecutionState, Schedule, Task
from scheduler.tasks import Completed, Failed
from scheduler.worker import DeliveryError, configured_scheduler

from .models import CharacterVoiceDecision


DESIGN_URL = "https://api.elevenlabs.io/v1/text-to-voice/design"
AUDITION_TEXT = (
    "你先别急，坐下来慢慢说。今天早上的事我已经问过了，门口那盏灯一直亮着，"
    "但没有人听见敲门声。你再仔细想想，离开的时候，有没有回头看一眼？"
    "好，我明白了。你把手里的东西放在桌上，我去给你倒杯水。等你准备好了，我们再说接下来怎么办。"
)
MAX_PREVIEW_BYTES = 4 * 1024 * 1024


def _design_voices(description, execution_id):
    if not settings.VOICE_DESIGN_API_KEY:
        raise DeliveryError("voice_design_not_configured", retryable=False)
    try:
        response = httpx.post(
            DESIGN_URL, headers={"xi-api-key": settings.VOICE_DESIGN_API_KEY},
            json={
                "voice_description": description,
                "text": AUDITION_TEXT,
                "model_id": "eleven_multilingual_ttv_v2",
                "seed": execution_id.int % (2**31),
            },
            timeout=20, trust_env=False,
        )
    except httpx.HTTPError as exc:
        raise DeliveryError("voice_design_transport_failed", retryable=False) from exc
    if response.status_code != 200:
        raise DeliveryError(f"voice_design_http_{response.status_code}", retryable=False)
    try:
        previews = response.json()["previews"]
        if not isinstance(previews, list) or not 2 <= len(previews) <= 3:
            raise ValueError("Unexpected audition count")
        clips = []
        for preview in previews:
            encoded = preview["audio_base_64"]
            if not isinstance(encoded, str) or len(encoded) > 2 * MAX_PREVIEW_BYTES:
                raise ValueError("Audition exceeds the media limit")
            audio = b64decode(encoded, validate=True)
            if not 4 <= len(audio) <= MAX_PREVIEW_BYTES or not (
                audio.startswith(b"ID3") or (audio[0] == 0xFF and audio[1] & 0xE0 == 0xE0)
            ):
                raise ValueError("Expected an MP3 audition")
            clips.append(audio)
        if len(set(clips)) != len(clips):
            raise ValueError("Voice design returned identical auditions")
        return clips
    except (ValueError, TypeError, KeyError) as exc:
        raise DeliveryError("voice_design_invalid_audio", retryable=False) from exc


def _upload_candidate(execution, number, audio):
    # If only some uploads succeeded before a retry, identical bytes can reuse their slot.
    slot = f"audition-{number}-{sha256(audio).hexdigest()[:16]}"
    try:
        grant = execution_upload_grant(execution, slot=slot, size_bytes=len(audio), content_type="audio/mpeg")
        response = httpx.put(grant["url"], content=audio, headers=grant["headers"], timeout=5, trust_env=False)
        if response.status_code != 412:
            response.raise_for_status()
    except (StorageUnavailable, UploadConflict, httpx.HTTPError) as exc:
        raise DeliveryError("voice_audition_upload_failed", retryable=False) from exc
    return slot, grant["uploadId"]


def _generate_candidates(execution, asset):
    scheduler = configured_scheduler()
    if not scheduler.workflow_is_current(execution.pk):
        raise DeliveryError("voice_execution_inactive", retryable=False)
    if not settings.STUDIO_MEDIA_BUCKET:
        raise DeliveryError("voice_storage_not_configured", retryable=False)
    clips = _design_voices(asset["description"], execution.pk)
    asset_key = f"production:voice:{uuid5(execution.task.schedule_id, asset['title'])}"
    outputs = []
    for number, clip in enumerate(clips, 1):
        slot, upload_id = _upload_candidate(execution, number, clip)
        outputs.append({
            "slot": slot, "assetKey": asset_key, "kind": "audio", "uploadId": upload_id,
            "title": f"{asset['title'][:180]} · 试音 {number}",
        })
    try:
        record = prepare_workflow_outputs(execution, {"outputs": outputs})
    except (StorageUnavailable, UploadConflict) as exc:
        raise DeliveryError("voice_audition_upload_failed", retryable=False) from exc
    with transaction.atomic():
        Schedule.objects.select_for_update().get(pk=execution.task.schedule_id)
        if not scheduler.workflow_is_current(execution.pk):
            raise DeliveryError("voice_execution_inactive", retryable=False)
        record(execution, {"outputs": outputs})


def advance_character_voice(request, inputs, checkpoint):
    execution = Execution.objects.select_related("task").get(pk=request.execution_id)
    if not checkpoint.get("auditionsReady"):
        with decision_lock(execution.pk) as acquired:
            if not acquired:
                raise DeliveryError("voice_auditions_preparing")
            if not AssetVersion.objects.filter(upload__execution=execution).exists():
                _generate_candidates(execution, inputs["asset"])
        return {"auditionsReady": True}

    decision = CharacterVoiceDecision.objects.filter(execution=execution).select_related("version__asset").first()
    if decision is None:
        # Use the managed workflow's existing bounded backoff while a producer listens.
        raise DeliveryError("voice_selection_pending")
    if decision.version is None:
        return Failed("voice_auditions_rejected", "制片已退回本轮声线候选，可以重试。")
    return Completed({
        "asset": {"assetKey": decision.version.asset.asset_key, "kind": "audio", "versionId": str(decision.version_id)},
    })


class VoiceDecisionConflict(Exception):
    pass


@transaction.atomic
def decide_character_voice(project, task_id, execution_id, version_id):
    Schedule.objects.select_for_update().get(pk=project.pk)
    task = Task.objects.get(pk=task_id, schedule_id=project.pk, task_type="character_voice")
    execution = Execution.objects.filter(pk=execution_id, task=task).first()
    if execution is None or task.current_execution_id != execution.pk:
        raise VoiceDecisionConflict("这批声线已过期，请打开当前候选。")
    decision = CharacterVoiceDecision.objects.filter(execution=execution).first()
    if decision is not None:
        if (str(decision.version_id) if decision.version_id else None) == version_id:
            return
        raise VoiceDecisionConflict("本轮声线已确认。")
    if execution.state != ExecutionState.ACCEPTED or execution.deadline_at <= timezone.now():
        raise VoiceDecisionConflict("当前执行已结束，请打开最新候选。")

    candidates = AssetVersion.objects.filter(upload__execution=execution, asset__project=project, asset__kind="audio")
    if version_id is None:
        if not candidates.exists():
            raise VoiceDecisionConflict("试音尚未生成。")
        version = None
    else:
        version = candidates.filter(pk=version_id).first()
        if version is None:
            raise VoiceDecisionConflict("只能采用本轮的声线候选。")
    CharacterVoiceDecision.objects.create(execution=execution, version=version)
