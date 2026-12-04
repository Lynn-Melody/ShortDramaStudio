"""Local-only deterministic media tool for private-upload integration tests."""

import hashlib
import hmac
import json
import math
import os
import re
import subprocess
import tempfile
import wave
import zlib
from datetime import datetime, timezone
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from struct import pack
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID, uuid5

ROOT = Path(os.environ.get("T08_MEDIA_DIR", "/jobs"))
ORIGIN = urlsplit(os.environ.get("T08_STORAGE_ORIGIN", "http://minio:9000"))
TOKEN = os.environ["T08_MEDIA_TOKEN"]
if not TOKEN:
    raise RuntimeError("Set a nonempty local media token.")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def png_file(path, view=None):
    def chunk(kind, data):
        payload = kind + data
        return pack(">I", len(data)) + payload + pack(">I", zlib.crc32(payload))

    width, height = (24, 32) if view else (1, 1)
    rgb = bytes.fromhex({"front": "c00000", "side": "00c000", "back": "0000c0"}.get(view, "203460"))
    pixels = (bytes(1) + rgb * width) * height
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b"")
    )


def wave_file(path, duration_ms):
    with wave.open(str(path), "wb") as audio:
        audio.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        audio.writeframes(b"\x00\x00" * (8 * duration_ms))


def video_file(path, duration_ms, first_frame=None):
    # Round up to the next frame so the media covers the requested shot.
    frames = math.ceil(duration_ms / 40)
    if not 1 <= frames <= 25 * 120:
        raise ValueError("Fixture supports videos of at most 120 seconds.")
    source = ["-loop", "1", "-framerate", "25", "-i", str(first_frame)] if first_frame else [
        "-f", "lavfi", "-i", "color=c=navy:s=64x64:r=25",
    ]
    subprocess.run([
        "ffmpeg", "-loglevel", "error", "-nostdin", *source, "-frames:v", str(frames),
        "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path),
    ], check=True, timeout=30)
    return frames * 40


def extract_handoff(source, output, out_ms):
    if type(out_ms) is not int or out_ms < 1:
        raise ValueError("The continuation out point must be positive integer milliseconds.")
    probe = subprocess.run([
        "ffprobe", "-v", "error", "-protocol_whitelist", "file", "-f", "mov", "-select_streams", "v:0", "-show_frames",
        "-show_entries", "frame=best_effort_timestamp_time", "-of", "json", str(source),
    ], check=True, timeout=30, capture_output=True)
    pts = [Decimal(frame["best_effort_timestamp_time"]) for frame in json.loads(probe.stdout)["frames"]]
    if not pts:
        raise ValueError("The continuation source has no video frames.")
    # Frame timestamps on the video timeline start at its first presented image.
    candidates = [(time - pts[0], index) for index, time in enumerate(pts) if (time - pts[0]) * 1000 < out_ms]
    if not candidates:
        raise ValueError("The cut has no retained video frame.")
    frame, index = max(candidates)
    subprocess.run([
        "ffmpeg", "-v", "error", "-nostdin", "-protocol_whitelist", "file", "-f", "mov", "-i", str(source), "-map", "0:v:0",
        "-vf", f"select=eq(n\\,{index})", "-frames:v", "1", str(output),
    ], check=True, timeout=30)
    return {"frameMs": int(frame * 1000), "outMs": out_ms}


def download_source(grant, destination):
    url = urlsplit(grant["url"])
    size = grant["sizeBytes"]
    if ((url.scheme, url.netloc) != (ORIGIN.scheme, ORIGIN.netloc) or url.fragment
            or not grant["contentType"].startswith("video/") or type(size) is not int or not 0 < size <= 256 * 1024**2):
        raise ValueError("Invalid local source read grant.")
    remaining = size
    with build_opener(NoRedirect()).open(url.geturl(), timeout=5) as response, destination.open("wb") as file:
        while chunk := response.read(min(128 * 1024, remaining + 1)):
            remaining -= len(chunk)
            if remaining < 0:
                raise ValueError("Continuation source exceeds its authorized size.")
            file.write(chunk)
    if remaining:
        raise ValueError("Continuation source is incomplete.")


def timestamp(ms):
    total, millis = divmod(ms, 1000)
    minutes, seconds = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02}.{millis:03}"


def files_for(task, inputs, directory, view=None, first_frame=None):
    def row(slot, content_type, duration=None):
        entry = {"slot": slot, "contentType": content_type, "sizeBytes": (directory / slot).stat().st_size}
        if duration is not None:
            entry["durationMs"] = duration
        return entry

    if task in ("character_asset", "scene_asset", "prop_asset", "shot_image"):
        png_file(directory / "main", view)
        return [row("main", "image/png")]
    if task in ("shot_dialogue", "shot_sound"):
        prefix, entries, duration = ("line", inputs["dialogue"], 600) if task == "shot_dialogue" else (
            "sound", inputs["sound"], 200)
        files = []
        for index, _ in enumerate(entries, 1):
            slot = f"{prefix}-{index}"
            wave_file(directory / slot, duration)
            files.append(row(slot, "audio/wav", duration))
        return files
    if task == "shot_video":
        path = directory / "main.mp4"
        duration = video_file(path, inputs["targetDurationMs"], first_frame)
        path.rename(directory / "main")
        files = [row("main", "video/mp4", duration)]
        if first_frame:
            first_frame.rename(directory / "handoff")
            files.append(row("handoff", "image/png"))
        return files
    if task != "episode_edit":
        raise ValueError("Unknown task type.")
    offset, cues, timeline = 0, ["WEBVTT\n"], []
    cuts = {shot["shotNumber"] - 1: shot["handoff"]["outMs"] for shot in inputs["shots"] if "handoff" in shot}
    for shot in inputs["shots"]:
        out_ms = cuts.get(shot["shotNumber"], shot["durationMs"])
        timeline.append({"offsetMs": offset, "outMs": out_ms, **shot})
        for dialogue in shot["dialogue"]:
            cues.append(f"{timestamp(offset + dialogue['startMs'])} --> {timestamp(offset + dialogue['endMs'])}\n"
                        f"{dialogue['text']}\n")
        offset += out_ms
    video_file(directory / "fixture.mp4", offset)
    (directory / "fixture.mp4").rename(directory / "video")
    (directory / "subtitles").write_text("\n".join(cues), encoding="utf-8")
    (directory / "timeline").write_text(json.dumps({"fixture": True, "shots": timeline}), encoding="utf-8")
    return [row("video", "video/mp4"), row("subtitles", "text/vtt"), row("timeline", "application/json")]


def job_path(job_id):
    return ROOT / str(UUID(job_id))


def manifest(job):
    return json.loads((job / "manifest.json").read_text(encoding="utf-8"))


def generate(body, key):
    plan = body.get("plan", {})
    step = plan.get("viewStep")
    job_id = str(uuid5(UUID(body["executionId"]), step)) if step else body["executionId"]
    if job_id != key:
        raise ValueError("Execution and idempotency key must match.")
    job = job_path(job_id)
    continuation = body["input"].get("continuation") if body["taskType"] == "shot_video" else None
    source = body.get("sourceRead")
    if continuation and (not source or source["versionId"] != continuation["source"]["versionId"]):
        raise ValueError("The read grant does not match the continuation version.")
    stable_body = {key: value for key, value in body.items() if key != "sourceRead"}
    fingerprint = hashlib.sha256(json.dumps(stable_body, sort_keys=True).encode()).hexdigest()
    if job.exists():
        previous = manifest(job)
        if previous["fingerprint"] != fingerprint:
            raise ValueError("Idempotency key has different input.")
        return {"jobId": job_id, **{key: value for key, value in previous.items() if key != "fingerprint"}}
    deadline = datetime.fromisoformat(body["deadlineAt"])
    if deadline <= datetime.now(timezone.utc):
        raise ValueError("Execution deadline passed.")
    with tempfile.TemporaryDirectory(dir=ROOT) as directory:
        temporary = Path(directory)
        work = temporary / "output"
        work.mkdir()
        first_frame = None
        result = {}
        if continuation:
            source_file = temporary / "source.mp4"
            download_source(source, source_file)
            first_frame = temporary / "handoff.png"
            result["handoff"] = extract_handoff(source_file, first_frame, continuation["outMs"])
        result["files"] = files_for(body["taskType"], body["input"], work, plan.get("view") if step else None, first_frame)
        (work / "manifest.json").write_text(json.dumps({"fingerprint": fingerprint, **result}), encoding="utf-8")
        work.rename(job)
    return {"jobId": job_id, **result}


def upload(body):
    job = job_path(body["jobId"])
    files = {entry["slot"]: entry for entry in manifest(job)["files"]}
    grants = body["grants"]
    if len(grants) != len(files) or {grant["slot"] for grant in grants} != files.keys():
        raise ValueError("Grants must cover every output slot once.")
    opener = build_opener(NoRedirect())
    for grant in grants:
        slot = grant["slot"]
        file = files[slot]
        url = urlsplit(grant["url"])
        headers = grant["headers"]
        if ((url.scheme, url.netloc) != (ORIGIN.scheme, ORIGIN.netloc) or url.fragment or grant["method"] != "PUT"
                or headers != {"Content-Type": file["contentType"], "Content-Length": str(file["sizeBytes"]),
                               "If-None-Match": "*"}):
            raise ValueError("Invalid local upload grant.")
        request = Request(url.geturl(), method="PUT", data=(job / slot).read_bytes(), headers=headers)
        try:
            with opener.open(request, timeout=5):
                pass
        except HTTPError as exc:
            if exc.code != 412:
                raise
    return {"uploaded": True}


class FixtureHandler(BaseHTTPRequestHandler):
    def reply(self, status, data):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if not hmac.compare_digest(self.headers.get("Authorization", ""), "Bearer " + TOKEN):
            self.reply(401, {"error": "Invalid media fixture credential."})
            return
        try:
            size = int(self.headers.get("Content-Length", 0))
            if not 0 < size <= 1024 * 1024:
                raise ValueError("Fixture payload exceeds its limit.")
            body = json.loads(self.rfile.read(size))
            if self.path == "/generate":
                result = generate(body, self.headers.get("Idempotency-Key"))
            elif self.path == "/upload":
                result = upload(body)
            else:
                self.reply(404, {"error": "Unknown fixture route."})
                return
        except (KeyError, TypeError, ValueError):
            self.reply(400, {"error": "Invalid fixture request."})
            return
        except (OSError, subprocess.SubprocessError):
            self.reply(503, {"error": "Fixture media generation or upload failed."})
            return
        self.reply(200, result)


if __name__ == "__main__":
    ROOT.mkdir(parents=True, exist_ok=True)
    HTTPServer(("0.0.0.0", 8021), FixtureHandler).serve_forever()
