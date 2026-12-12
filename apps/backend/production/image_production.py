"""Worker-owned image production records and approved frame formatting."""

import logging
from dataclasses import dataclass, field
from io import BytesIO
from uuid import uuid5

from PIL import Image, ImageOps

from scheduler.tasks import Failed
from scheduler.worker import DeliveryError


CHECK_VERSION = "image-production-check-v1"
WORKFLOW_VERSION = "image-production-v1"
logger = logging.getLogger(__name__)


@dataclass
class ImageProduction:
    settings: dict
    identity: dict
    attempt: int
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


def image_file(upload, pixels):
    return {
        "uploadId": str(upload.pk), "objectKey": upload.object_key, "contentType": upload.content_type,
        "width": pixels.width, "height": pixels.height,
    }


def format_frame(pixels, size):
    target = (size["width"], size["height"])
    if pixels.size == target:
        return None
    # The project explicitly opts in to a centered crop followed by resampling.
    formatted = ImageOps.fit(pixels, target, method=Image.Resampling.LANCZOS)
    output = BytesIO()
    formatted.save(output, format="JPEG", quality=95)
    return output.getvalue()


def add_image_record(checkpoint, report):
    if report is None:
        return checkpoint
    return {**checkpoint, "imageProductionRecords": [*checkpoint.get("imageProductionRecords", ()), report]}


def candidate_record(checkpoint):
    return {
        **checkpoint["productionCandidateFile"], "attempt": checkpoint.get("round", 0),
        "consistencyCheck": checkpoint.get("productionCheck", {"outcome": "unavailable", "findings": []}),
        "review": checkpoint.get("review"),
    }


def production_result(checkpoint):
    return {
        "images": checkpoint["imageProductionRecords"],
        "candidates": [*checkpoint.get("imageProductionCandidates", ()), candidate_record(checkpoint)],
    }


def production_repair(checkpoint):
    if "imageProductionRecords" not in checkpoint:
        return {}
    return {
        "imageProductionRecords": checkpoint["imageProductionRecords"],
        "imageProductionCandidates": [*checkpoint.get("imageProductionCandidates", ()), candidate_record(checkpoint)],
    }


def advance_production_check(request, inputs, checkpoint, agent_request, advance_agent, *, prompt, refs=()):
    try:
        result = advance_agent(
            request, checkpoint, agent_request, result_key="productionCheck",
            step_key=f"image-production-check.{checkpoint.get('round', 0)}", version=CHECK_VERSION,
            role="image_producer", agent_id=inputs["imageProduction"]["agent"],
            session_name=f"{request.task_id}/image-production", input_refs=refs, prompt=prompt,
        )
    except DeliveryError as exc:
        result = Failed(exc.code)
    if isinstance(result, Failed):
        return {**checkpoint, "productionCheck": {
            "outcome": "unavailable", "findings": [], "errorCode": result.error_code,
        }}
    return result
