"""Assemble only adopted native-audio shots, using their actual retained ranges."""

import json
from hashlib import sha256
from html import escape
from math import isfinite
from pathlib import Path
from tempfile import TemporaryDirectory

from contracts.production_v1 import production_asset_key
from scheduler.locks import decision_lock
from scheduler.models import Execution
from scheduler.tasks import Completed, Failed
from scheduler.worker import DeliveryError, configured_scheduler

from .models import Shot
from .shot_video_workflow import (
    MAX_VIDEO_BYTES, VIDEO_TYPE, _copy_private, _ffmpeg, _reference, _stored_object, _upload,
)


OUTPUTS = {
    "video": (VIDEO_TYPE, "原声粗剪"),
    "subtitles": ("text/vtt", "镜头级字幕"),
    "timeline": ("application/json", "剪辑时间轴"),
}


def _timeline(project_id, inputs):
    number = inputs["episodeNumber"]
    rows = list(Shot.objects.filter(episode__project_id=project_id, episode__number=number).order_by("number"))
    shots = inputs["shots"]
    if not rows or len(rows) != len(shots):
        raise DeliveryError("rough_cut_incomplete_episode", retryable=False)
    clips = []
    offset = 0
    for index, (row, shot) in enumerate(zip(rows, shots, strict=True)):
        if (not row.video or "nativeAudio" not in row.video
                or shot != {"shotNumber": row.number, "dialogue": [], "sound": [], **row.video}):
            raise DeliveryError("rough_cut_unadopted_shot", retryable=False)
        # EditInput already validates the exact handoff source and protects spoken dialogue.
        following = shots[index + 1] if index + 1 < len(shots) else {}
        out = following.get("handoff", {}).get("outMs", shot["durationMs"])
        clips.append({
            "shotNumber": row.number, "source": shot["video"], "sourceDurationMs": shot["durationMs"],
            "sourceInMs": 0, "sourceOutMs": out, "startMs": offset, "endMs": offset + out,
            "dialogue": row.spec["dialogue"], **({"handoff": shot["handoff"]} if "handoff" in shot else {}),
        })
        offset += out
    return {
        "schemaVersion": "native-rough-cut-v1", "episodeNumber": number, "title": inputs["title"],
        "durationMs": offset, "captionTiming": "shot", "audio": "native", "clips": clips,
    }


def _timestamp(ms):
    minutes, seconds = divmod(ms, 60000)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02}:{minutes:02}:{seconds // 1000:02}.{seconds % 1000:03}"


def _subtitles(timeline):
    cues = ["WEBVTT\n\n"]
    for clip in timeline["clips"]:
        if not clip["dialogue"]:
            continue
        cues.append(f'{_timestamp(clip["startMs"])} --> {_timestamp(clip["endMs"])}\n')
        for line in clip["dialogue"]:
            spoken = f'{line["speaker"]}：{line["text"]}'
            cues.append(escape(" ".join(spoken.splitlines()), quote=False) + "\n")
        cues.append("\n")
    return "".join(cues).encode()


def _streams(path):
    raw = _ffmpeg([
        "ffprobe", "-v", "error", "-protocol_whitelist", "file", "-f", "mov",
        "-show_entries", "stream=codec_type,codec_name,width,height,duration,start_time", "-of", "json", str(path),
    ], "rough_cut_invalid_media")
    try:
        streams = json.loads(raw)["streams"]
        video, audio = [next(s for s in streams if s["codec_type"] == kind) for kind in ("video", "audio")]
        if not (video["width"] > 0 and video["height"] > 0 and float(audio["duration"]) > 0):
            raise ValueError
        if not isfinite(float(video["start_time"])) or not float(video["duration"]) > 0:
            raise ValueError
        return video, audio
    except (KeyError, StopIteration, ValueError, TypeError) as exc:
        raise DeliveryError("rough_cut_invalid_media", retryable=False) from exc


def _render(execution, timeline, directory):
    # Normalize one shot at a time. A long episode must not open every decoder at once.
    manifest = ["ffconcat version 1.0"]
    canvas = None
    ffmpeg = ["ffmpeg", "-v", "error", "-nostdin", "-xerror", "-protocol_whitelist", "file"]
    for index, clip in enumerate(timeline["clips"]):
        source = _reference(execution, clip["source"], "video").upload
        if source.content_type != VIDEO_TYPE:
            raise DeliveryError("rough_cut_invalid_media", retryable=False)
        path = directory / f"{index}.mp4"
        _copy_private(source, path, MAX_VIDEO_BYTES)
        video, _ = _streams(path)
        origin = float(video["start_time"])
        if abs(float(video.get("duration", 0)) * 1000 - clip["sourceDurationMs"]) > 2:
            raise DeliveryError("rough_cut_duration_mismatch", retryable=False)
        if canvas is None:
            canvas = tuple(n + n % 2 for n in (video["width"], video["height"]))
        w, h = canvas
        seconds = f'{clip["sourceOutMs"] / 1000:.3f}'
        segment = directory / f"{index}.mkv"
        # Explicit durations keep non-frame-aligned cuts from accumulating drift.
        # Anchor both streams to the first picture. first_pts pads late audio and trims early audio.
        # Keep PCM until the final encode so AAC priming happens only once.
        _ffmpeg([
            *ffmpeg, "-copyts", "-f", "mov", "-i", str(path), "-map", "0:v:0", "-map", "0:a:0",
            "-vf", f"setpts=PTS-STARTPTS,trim=end={seconds},scale={w}:{h}:force_original_aspect_ratio=decrease,"
                   f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1",
            "-af", f"asetpts=PTS-({origin:.6f})/TB,aresample=48000:first_pts=0,apad,atrim=end={seconds}",
            "-vsync", "vfr", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-bf", "0", "-threads", "4",
            "-preset", "veryfast", "-crf", "18", "-c:a", "pcm_s16le", "-ac", "2", "-map_metadata", "-1",
            str(segment),
        ], "rough_cut_normalization_failed", timeout=120)
        manifest.extend([f"file {segment.name}", f"duration {seconds}"])
        path.unlink()

    concat = directory / "clips.txt"
    concat.write_text("\n".join(manifest) + "\n", encoding="ascii")
    target = directory / "episode.mp4"
    _ffmpeg([
        *ffmpeg, "-f", "concat", "-safe", "1", "-i", concat.as_posix(), "-map", "0:v:0", "-map", "0:a:0",
        "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(target),
    ], "rough_cut_concat_failed", timeout=300)
    video, audio = _streams(target)
    if (video["codec_name"] != "h264" or audio["codec_name"] != "aac"
            or any(abs(float(s.get("duration", 0)) * 1000 - timeline["durationMs"]) > 100 for s in (video, audio))):
        raise DeliveryError("rough_cut_duration_mismatch", retryable=False)
    return target


def advance_rough_cut(request, inputs):
    with decision_lock(request.execution_id) as acquired:
        if not acquired:
            raise DeliveryError("rough_cut_other_worker_active")
        if not configured_scheduler().workflow_is_current(request.execution_id):
            return Failed("rough_cut_execution_inactive")
        execution = Execution.objects.select_related("task").get(pk=request.execution_id)
        timeline = _timeline(request.schedule_id, inputs)
        payload = json.dumps(timeline, ensure_ascii=False, sort_keys=True).encode()
        metadata = {"timeline-hash": sha256(payload).hexdigest()}
        outputs = []
        episode = inputs["episodeNumber"]
        for slot, (mime, title) in OUTPUTS.items():
            if stored := _stored_object(execution, slot, mime):
                upload_id, tags = stored
                if tags.get("timeline-hash") != metadata["timeline-hash"]:
                    raise DeliveryError("rough_cut_source_conflict", retryable=False)
            elif slot == "video":
                with TemporaryDirectory() as temp:
                    target = _render(execution, timeline, Path(temp))
                    with target.open("rb") as data:
                        upload_id = _upload(execution, slot, data, target.stat().st_size, mime, metadata=metadata)
            else:
                content = payload if slot == "timeline" else _subtitles(timeline)
                upload_id = _upload(execution, slot, content, len(content), mime, metadata=metadata)
            outputs.append({
                "slot": slot, "assetKey": production_asset_key(episode, slot), "kind": slot,
                "title": f"第 {episode} 集 · {title}", "uploadId": upload_id,
            })
        return Completed({"data": {}, "outputs": outputs})
