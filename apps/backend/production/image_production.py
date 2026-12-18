"""Worker-owned image production records and approved frame formatting."""

import logging
from dataclasses import dataclass, field
from io import BytesIO
from uuid import uuid5

from django.conf import settings
from PIL import Image, ImageOps

from contracts.production_v1 import MAX_NATIVE_VIDEO_FRAME_EDGE, MIN_NATIVE_VIDEO_FRAME_EDGE
from scheduler.tasks import Failed


CHECK_VERSION = "image-production-check-v1"
WORKFLOW_VERSION = "image-production-v1"
logger = logging.getLogger(__name__)


@dataclass
class ImageProduction:
    settings: dict
    identity: dict
    attempt: int
    provider: str
    repair: bool = False
    provider_details: dict = field(default_factory=dict)

    def media_plan(self, plan):
        # The provider is configured on the Worker. These fields describe the fixed request.
        return {**plan, "production": {
            **self.identity, "workflowVersion": WORKFLOW_VERSION,
            "operation": "repair" if self.repair else "generate",
        }}

    def record(self, upload, pixels, plan):
        return {
            **self.identity, "view": plan["view"], "attempt": self.attempt,
            "operation": "repair" if self.repair else "generate",
            "requestId": str(uuid5(upload.execution_id, plan["viewStep"])),
            "workflowVersion": WORKFLOW_VERSION, **self.provider_details,
            "references": [
                {key: value for key, value in ref.items() if key in ("assetKey", "versionId", "uploadId", "view")}
                for ref in plan["references"]
            ],
            **image_file(upload, pixels),
        }

    def report_failure(self, request, plan, error):
        logger.warning("Image production execution %s step %s failed: %s",
                       request.execution_id, plan["viewStep"], error.code)


def configured_image_provider():
    return "seedream" if settings.SEEDREAM_IMAGES else "image-media"


def image_provider_ready(provider):
    if provider == "seedream":
        return bool(settings.SEEDREAM_API_KEY)
    return bool(settings.IMAGE_MEDIA_URL and settings.IMAGE_MEDIA_TOKEN)


def image_file(upload, pixels):
    return {
        "uploadId": str(upload.pk), "objectKey": upload.object_key, "contentType": upload.content_type,
        "width": pixels.width, "height": pixels.height,
    }


def _compatible_frame_size(width, height):
    short, long = sorted((width, height))
    long = min(long, short * 5 // 2)
    if short < MIN_NATIVE_VIDEO_FRAME_EDGE:
        long = long * MIN_NATIVE_VIDEO_FRAME_EDGE // short
        short = MIN_NATIVE_VIDEO_FRAME_EDGE
    elif long > MAX_NATIVE_VIDEO_FRAME_EDGE:
        short = (short * MAX_NATIVE_VIDEO_FRAME_EDGE + long - 1) // long
        long = MAX_NATIVE_VIDEO_FRAME_EDGE
    return (short, long) if width <= height else (long, short)


def format_frame(pixels, size=None):
    target = (size["width"], size["height"]) if size else _compatible_frame_size(*pixels.size)
    if pixels.size == target:
        return None
    # Apply the requested format or the smallest crop and resize required by native video.
    formatted = ImageOps.fit(pixels, target, method=Image.Resampling.LANCZOS)
    output = BytesIO()
    formatted.save(output, format="JPEG", quality=95)
    return output.getvalue()


def add_image_record(checkpoint, report):
    return {**checkpoint, "imageProductionRecords": [*checkpoint.get("imageProductionRecords", ()), report]}


def candidate_record(checkpoint):
    return {
        **checkpoint["productionCandidateFile"], "attempt": checkpoint.get("round", 0),
        "consistencyCheck": checkpoint["productionCheck"],
        "review": checkpoint.get("rawImageReview", checkpoint["review"]),
        **({"earlierReview": checkpoint["uncitedImageReview"]} if "uncitedImageReview" in checkpoint else {}),
        # A person's ruling on a blocked review of this candidate.
        **({"humanReview": checkpoint["candidateDecision"]} if "candidateDecision" in checkpoint else {}),
    }


def production_result(checkpoint):
    result = {
        "images": checkpoint["imageProductionRecords"],
        "candidates": [*checkpoint.get("imageProductionCandidates", ()), candidate_record(checkpoint)],
    }
    # Each human decision on this task may have paid for one more image round, of any review kind.
    rounds = len(checkpoint.get("humanDecisions", ()))
    return {**result, "humanRounds": rounds} if rounds else result


def production_repair(checkpoint):
    return {
        "imageProvider": checkpoint["imageProvider"],
        "imageProductionRecords": checkpoint["imageProductionRecords"],
        "imageProductionCandidates": [*checkpoint.get("imageProductionCandidates", ()), candidate_record(checkpoint)],
    }


def advance_production_check(request, inputs, checkpoint, agent_request, advance_agent, *, prompt, refs=()):
    return advance_agent(
        request, checkpoint, agent_request, result_key="productionCheck",
        step_key=f"image-production-check.{checkpoint.get('round', 0)}", version=CHECK_VERSION,
        role="image_producer", agent_id=inputs["imageProduction"]["agent"],
        session_name=f"{request.task_id}/image-production", input_refs=refs, prompt=prompt,
        failure=Failed("image_production_check_failed", "图片制作未完成实际候选的一致性检查。"),
    )
