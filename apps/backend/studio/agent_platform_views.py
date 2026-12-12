"""Execution grants for the Agent service. They confer no workflow write access."""

from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework.exceptions import NotFound
from rest_framework.response import Response

from contracts import agent_platform_v1 as schema
from contracts import workflow_v1 as v1
from contracts.production_v1 import (
    ART_ASSET_PROMPT_V1, ASSET_PROMPT_REVIEW_V2, SOURCED_BREAKDOWN, script_paragraphs, validated,
)
from media.models import AssetVersion, ExecutionUpload
from media.storage import sign_preview
from production.global_visual_workflow import GLOBAL_IMAGE_REVIEW_V2
from production.models import Project
from scheduler.models import DispatchKind
from scheduler.worker import configured_scheduler

from .workflow_auth import PlatformAgentAuthentication
from .workflow_views import ERRORS, WorkflowConflict, WorkflowView


IMAGE_REVIEW_WORKFLOWS = ("global_visual_asset", "shot_image")
SHEET_ORDER = ("front", "side", "back", "overview", "reverse", "prop")


def review_uploads(fixed):
    """Uploads the current image reviewer may read: the candidate and the full-size views it was built from."""
    uploads = {fixed["candidateUploadId"]} if fixed.get("candidateUploadId") else set()
    uploads.update(fixed[key] for key in ("handoffUploadId", "videoReviewUploadId") if key in fixed)
    return uploads | {item["uploadId"] for item in fixed.get("imageReviewViewUploads", ())}


def input_refs(fixed):
    pending = [fixed]
    refs = {}
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            if all(isinstance(value.get(key), str) for key in ("versionId", "assetKey", "kind")):
                key = value["versionId"], value["assetKey"], value["kind"]
                refs[key] = dict(zip(("versionId", "assetKey", "kind"), key, strict=True))
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    return [refs[key] for key in sorted(refs)]


class AgentExecutionView(WorkflowView):
    authentication_classes = [PlatformAgentAuthentication]

    def accepted(self, execution_id, scope):
        execution = self.execution(execution_id, scope)
        if not execution.workflow_accepted_at:
            raise NotFound()
        dispatch = get_object_or_404(execution.dispatches, kind__in=(DispatchKind.WORKFLOW, DispatchKind.MANAGED))
        fixed = dispatch.payload["input"]
        snapshot = execution.snapshot["input"]
        if (dispatch.kind == DispatchKind.MANAGED and dispatch.payload["name"] == "native_shot_video"
                and snapshot.get("videoProducer")):
            checkpoint = dispatch.payload.get("checkpoint", {})
            fixed = dict(fixed)
            if handoff := checkpoint.get("handoff"):
                fixed["handoffUploadId"] = handoff["uploadId"]
            if candidate := checkpoint.get("candidate"):
                fixed["videoReviewUploadId"] = candidate["reviewUploadId"]
                fixed["durationMs"] = candidate["durationMs"]
        if dispatch.kind == DispatchKind.MANAGED and dispatch.payload["name"] == "episode_breakdown":
            if snapshot.get("breakdownVersion") == SOURCED_BREAKDOWN:
                fixed = {key: value for key, value in fixed.items() if key != "script"}
                fixed["scriptParagraphs"] = [
                    {"number": number, "text": text} for number, text in script_paragraphs(snapshot["script"])
                ]
        if dispatch.kind == DispatchKind.MANAGED and dispatch.payload["name"] in IMAGE_REVIEW_WORKFLOWS:
            checkpoint = dispatch.payload.get("checkpoint", {})
            if dispatch.payload["name"] == "shot_image" and "shotDesignContext" in snapshot:
                fixed = {**fixed, "shotDesignContext": snapshot["shotDesignContext"]}
            if agents := snapshot.get("assetPromptAgents"):
                fixed = dict(fixed)
                published = agents.get("writerVersion") == ART_ASSET_PROMPT_V1
                if published:
                    for key in ("characterDesign", "designReferences"):
                        if key in execution.snapshot["input"]:
                            fixed[key] = execution.snapshot["input"][key]
                approved = checkpoint.get("approvedPrompts")
                revising = checkpoint.get("promptReviewVersion") == ASSET_PROMPT_REVIEW_V2 and (
                    checkpoint.get("round") or checkpoint.get("promptWork", {}).get("attempt")
                )
                if approved or (revising and not published):
                    for key in ("visualGuide", "characterDesign", "designReferences"):
                        fixed.pop(key, None)
                    fixed["asset"] = {key: fixed["asset"][key] for key in ("assetKey", "kind", "title")}
                if approved:
                    fixed["imageReviewChecks"] = {view: value["checks"] for view, value in approved.items()}
                    if checkpoint.get("imageReviewVersion") == GLOBAL_IMAGE_REVIEW_V2:
                        fixed["imageReviewPrompts"] = {view: value["prompt"] for view, value in approved.items()}
                else:
                    fixed["idea"] = Project.objects.values_list("idea", flat=True).get(pk=execution.task.schedule_id)
            if candidate := checkpoint.get("candidateUploadId"):
                if policy := snapshot.get("imageProduction"):
                    fixed = {**fixed, "imageProductionAgentId": policy["agent"]}
                    used = {ref["versionId"] for record in checkpoint.get("imageProductionRecords", ())
                            for ref in record["references"] if "versionId" in ref}
                    approved_refs = [ref for ref in snapshot.get("designReferences", ()) if ref["versionId"] in used]
                    if approved_refs:
                        fixed["designReferences"] = approved_refs
                views = ["frame"] if dispatch.payload["name"] == "shot_image" else sorted(checkpoint.get("views", {}))
                fixed = {**fixed, "candidateUploadId": candidate, "imageReviewViews": [*views, "all"]}
                generated = checkpoint.get("views", {})
                if dispatch.payload["name"] == "global_visual_asset" and len(generated) > 1:
                    # The composite shrinks every view; small identifying details are judged on the originals.
                    fixed["imageReviewViewUploads"] = [
                        {"view": view, "uploadId": generated[view]} for view in SHEET_ORDER if view in generated
                    ]
        return execution, fixed

    def active(self, execution):
        return configured_scheduler().workflow_is_current(execution.pk)


class AgentContext(AgentExecutionView):
    @extend_schema(parameters=[v1.ExecutionScope], responses={200: schema.AgentExecutionContext, **ERRORS})
    def get(self, request, executionId):
        scope = validated(v1.ExecutionScope, request.query_params)
        execution, fixed = self.accepted(executionId, scope)
        return self.present_context(execution, fixed, active=self.active(execution))

    @extend_schema(request=v1.ExecutionIdentity, responses={200: schema.AgentExecutionContext, **ERRORS},
                   summary="Reserve provider reconciliation before a new external submission")
    def post(self, request, executionId):
        scope = validated(v1.ExecutionIdentity, request.data)
        execution, fixed = self.accepted(executionId, scope)
        reserved = configured_scheduler().reserve_provider_request(execution.id)
        return self.present_context(execution, fixed, active=reserved)

    @staticmethod
    def present_context(execution, fixed, *, active):
        return Response(schema.AgentExecutionContext({
            "active": active, "deadlineAt": execution.deadline_at, "fixedInput": fixed, "inputRefs": input_refs(fixed),
        }).data, headers={"Cache-Control": "no-store"})


class AgentInputReads(AgentExecutionView):
    @extend_schema(request=schema.AgentInputReadRequest,
                   responses={200: schema.AgentInputReadGrant, 409: v1.WorkflowError, 503: v1.WorkflowError, **ERRORS})
    def post(self, request, executionId):
        data = validated(schema.AgentInputReadRequest, request.data)
        execution, fixed = self.accepted(executionId, data)
        review_upload = None
        if "uploadId" in data:
            review_upload = str(data["uploadId"])
            if review_upload not in review_uploads(fixed):
                raise NotFound()
            upload = get_object_or_404(ExecutionUpload, pk=data["uploadId"], execution=execution)
            identity = {"uploadId": upload.pk}
        else:
            upload = self.fixed_version_upload(execution, fixed, data["versionId"])
            identity = {"versionId": data["versionId"]}
        if not self.active(execution):
            raise WorkflowConflict("Execution can no longer read fixed inputs.")
        url, expires_at = sign_preview(upload, deadline_at=execution.deadline_at)
        if not self.active(execution) or (
            review_upload is not None and review_upload not in review_uploads(self.accepted(executionId, data)[1])
        ):
            raise WorkflowConflict("Execution can no longer read fixed inputs.")
        return Response(schema.AgentInputReadGrant({
            **identity, "method": "GET", "url": url, "expiresAt": expires_at,
            "contentType": upload.content_type, "sizeBytes": upload.size_bytes,
        }).data, headers={"Cache-Control": "no-store"})

    @staticmethod
    def fixed_version_upload(execution, fixed, version_id):
        permitted = [ref for ref in input_refs(fixed) if ref["versionId"] == version_id]
        if not permitted:
            raise NotFound()
        version = get_object_or_404(
            AssetVersion.objects.select_related("upload", "asset"), pk=version_id,
            asset__project_id=execution.task.schedule_id,
        )
        if not any(ref["assetKey"] == version.asset.asset_key and ref["kind"] == version.asset.kind for ref in permitted):
            raise NotFound()
        return version.upload
