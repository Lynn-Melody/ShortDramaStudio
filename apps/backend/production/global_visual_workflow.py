"""Generate, review, and adopt private production images."""

import json
import re
from base64 import b64encode
from difflib import SequenceMatcher
from contextlib import closing
from io import BytesIO
from uuid import uuid5

import httpx
from botocore.exceptions import BotoCoreError, ClientError
from django.conf import settings
from django.utils import timezone
from PIL import Image, ImageOps
from rest_framework.exceptions import ValidationError

from contracts.agent_platform_v1 import MAX_REVIEW_IMAGE_BYTES as MAX_IMAGE_BYTES
from contracts.production_v1 import (
    ART_ASSET_PROMPT_V1, ASSET_PROMPT_REVIEW_V2, MAX_IMAGE_PIXELS, ArtAssetPromptDraft,
    AssetPromptReviewV2, validated,
)
from media.models import AssetVersion, ExecutionUpload
from media.storage import StorageUnavailable, UploadConflict, storage_client
from media.uploads import authorize_upload
from production import human_review
from production.human_review_workflow import (
    BLOCKED, HOLD, blocked, consume, hold, keep_blocked, next_round, previous_comment,
)
from production.image_production import (
    ImageProduction, add_image_record, advance_production_check, configured_image_provider, format_frame, image_file,
    image_provider_ready, production_repair, production_result,
)
from production.seedream import (
    SEEDREAM_CONTENT_TYPE, SEEDREAM_MAX_REFERENCES, SEEDREAM_MODEL, seedream_image, seedream_prompt,
)
from scheduler.locks import decision_lock
from scheduler.models import Execution
from scheduler.service import StateConflict
from scheduler.tasks import Completed, Failed, PlanError
from scheduler.worker import DeliveryError, configured_scheduler


FORMATS = {"image/png": "PNG", "image/jpeg": "JPEG", "image/webp": "WEBP"}
BASE_VIEWS = {"side": "front", "back": "front", "reverse": "overview"}
VIEWS = {
    "front": "正面全身，平视，直立，自然姿态。四肢、头发、服饰和配件完整入镜，中性背景。",
    "side": "标准侧面全身，严格保持参考图中的人物、体型、比例、服饰和配件，镜头平视。",
    "back": "标准背面全身，严格保持参考图中的人物、体型、比例、服饰和配件，镜头平视。",
    "overview": "交代场景全貌。室内优先斜俯视，室外使用能展示布局的高位全景。明确入口、通道、关键陈设的相对位置。",
    "prop": "清楚展示道具的外形、材质、比例及剧情所需的辨识特征。",
}
# Share of a quote covered by matching runs of at least three characters.
RECHECK_MATCH = 0.8
SCOPED_RECHECK = (
    "复审只能提出两类意见：上一轮意见没有落实，quote 引用仍未改好的原文；或改稿新写入的文字有问题。"
    "改稿未改动的原文，以及按你上一轮建议写入的文字，不再提出，平台会舍弃这类意见。"
)
IDEA_ATTRIBUTION = "说某条要求出自原始 Idea 时，必须能在固定输入的 idea 原文中找到；其余设计来自美术规划。"
IDEA_PRECEDENCE_REVISION = (
    "上一轮审核指出原始 Idea 与美术规划对同一特征互相矛盾。以原始 Idea 为准改写该特征，"
    "删去美术规划中与之矛盾的描述，其余已确认内容保持不变。"
)
IDEA_PRECEDENCE_RECHECK = (
    "上一轮的上游冲突已交由编写者按原始 Idea 为准改写。改稿符合原始 Idea 时，"
    "不要因为它与美术规划不同再次返回 upstream_conflict。"
)
GLOBAL_IMAGE_REVIEW_V2 = "global-image-review-v2"
CHARACTER_FRONT = "character_front"
IMAGE_REVIEW_OVERRIDE = "image_review_override"
APPROVED_FRONT_FLAGGED = Failed(
    "image_review_needs_confirmation", "正面已通过人工审核，成图审核仍指出正面问题，需要人工确认。",
)
IMAGE_REVIEW_DEFECTS = ("画风不符", "画错对象", "缺少视图", "文字或水印", "结构崩坏")
ART_IMAGE_REVIEW_DEFECTS = (*IMAGE_REVIEW_DEFECTS, "三视图不一致", "视角错误")
ASSET_PROMPT_SCOPE = (
    "只有原始 Idea 对这个素材明确要求、且能在当前静态视图中看到的特征可成为成图必验项。"
    "美术规划可指导画风、构图和连续性；它、历史稿件、已批准的提示词和成图反馈都不能新增必验项。"
    "成图反馈只用于修正违反这些要求的画面问题。精确色值、尺寸、局部亮边、阴影和微小纹理，"
    "只有原始 Idea 明确要求该素材体现且能在图中可靠辨认时，才可成为要求。"
)


def _views(asset):
    if asset["kind"] == "character":
        return {view: VIEWS[view] for view in ("front", "side", "back")}
    if asset["kind"] == "scene":
        views = {"overview": VIEWS["overview"]}
        if prompt := asset.get("reverseViewPrompt"):
            views["reverse"] = "保持全貌图的空间布局，补充反向视角。" + prompt
        return views
    return {"prop": VIEWS["prop"]}


def _media_request(request, endpoint, body, *, key=None):
    if not settings.IMAGE_MEDIA_URL or not settings.IMAGE_MEDIA_TOKEN:
        raise DeliveryError("image_media_unconfigured", retryable=False)
    remaining = (request.deadline_at - timezone.now()).total_seconds()
    if remaining <= 0:
        raise DeliveryError("image_media_deadline_elapsed")
    headers = {"Authorization": f"Bearer {settings.IMAGE_MEDIA_TOKEN}"}
    if key is not None:
        headers["Idempotency-Key"] = key
    try:
        response = httpx.post(f"{settings.IMAGE_MEDIA_URL.rstrip('/')}/{endpoint}", json=body,
                              headers=headers, timeout=min(5, remaining), trust_env=False)
    except (httpx.HTTPError, ValueError) as exc:
        raise DeliveryError("image_media_transport_failed") from exc
    if response.status_code not in (200, 202):
        raise DeliveryError("image_media_rejected", retryable=response.status_code in (408, 425, 429)
                            or response.status_code >= 500)
    try:
        result = response.json()
        if isinstance(result, dict):
            return result
    except ValueError:
        pass
    raise DeliveryError("image_media_invalid_response")


def read_upload_image(upload):
    if upload.content_type not in FORMATS or not 0 < upload.size_bytes <= MAX_IMAGE_BYTES:
        raise DeliveryError("invalid_reference_image", retryable=False)
    try:
        with closing(storage_client()) as client:
            obj = client.get_object(Bucket=upload.bucket, Key=upload.object_key)
            with closing(obj["Body"]) as body:
                data = body.read(MAX_IMAGE_BYTES + 1)
    except (StorageUnavailable, BotoCoreError, ClientError) as exc:
        raise DeliveryError("image_storage_unavailable") from exc
    if len(data) != upload.size_bytes or obj.get("ContentType") != upload.content_type:
        raise DeliveryError("invalid_reference_image", retryable=False)
    return data, _image_pixels(data, upload.content_type)


def _image_pixels(data, content_type):
    try:
        with Image.open(BytesIO(data), formats=[FORMATS[content_type]]) as image:
            if (min(image.size) < 2 or image.width * image.height > MAX_IMAGE_PIXELS
                    or getattr(image, "n_frames", 1) != 1):
                raise ValueError
            return ImageOps.exif_transpose(image).convert("RGB")
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise DeliveryError("invalid_reference_image", retryable=False) from exc


def read_execution_image(execution, upload_id):
    upload = ExecutionUpload.objects.get(pk=upload_id, execution=execution)
    return upload, *read_upload_image(upload)


def _upload_grant(execution, slot, size, mime):
    try:
        return authorize_upload(execution, slot=slot, size_bytes=size, content_type=mime)
    except StorageUnavailable as exc:
        raise DeliveryError("image_storage_unavailable") from exc
    except UploadConflict as exc:
        raise DeliveryError("image_upload_conflict", retryable=False) from exc


def _repair_reference(checkpoint, view):
    prior = checkpoint.get("repairViews", {}).get(view)
    if prior:
        # Dependent views regenerated from a changed base should follow that new base only.
        if not any(issue["view"] in (view, "all") for issue in checkpoint["repairIssues"]):
            return None
    return prior


def _generate(request, execution, inputs, checkpoint, view):
    attempt = checkpoint.get("round", 0)
    step = f"r{attempt}-{view}"
    refs = []
    approved = checkpoint["approvedPrompts"][view]
    reference_view = approved["baseView"]
    reference_id = checkpoint.get("views", {}).get(reference_view)
    if reference_view != "none" and not reference_id:
        raise DeliveryError("art_asset_missing_base_view", retryable=False)
    if reference_id:
        source, raw, _ = read_execution_image(execution, reference_id)
        refs.append({"view": reference_view, "uploadId": str(source.pk),
                     "contentType": source.content_type,
                     "base64": b64encode(raw).decode()})
    prior = _repair_reference(checkpoint, view)
    # On repair, keep the canonical design reference and attach the rejected view last.
    if prior:
        source, raw, _ = read_execution_image(execution, prior)
        refs.append({"view": view, "uploadId": str(source.pk),
                     "contentType": source.content_type, "base64": b64encode(raw).decode()})
    if version_id := approved.get("referenceVersionId"):
        fixed = next(ref for ref in inputs["designReferences"] if ref["versionId"] == version_id)
        version = AssetVersion.objects.select_related("upload").filter(
            pk=version_id, asset__project_id=request.schedule_id, asset__asset_key=fixed["assetKey"],
            asset__kind=fixed["kind"], upload__execution__task__schedule_id=request.schedule_id,
        ).first()
        if version is None:
            raise DeliveryError("art_asset_reference_unavailable", retryable=False)
        raw, _ = read_upload_image(version.upload)
        # Put the adopted design reference before any rejected candidate used during repair.
        refs.insert(0, {**fixed, "view": "whole", "contentType": version.upload.content_type,
                        "base64": b64encode(raw).decode()})
    plan = {"viewStep": step, "view": view, "instructions": approved["prompt"], "references": refs}
    return produce_image(request, execution, {}, plan, ImageProduction(
        inputs["imageProduction"], {"assetKey": inputs["asset"]["assetKey"]}, attempt, checkpoint["imageProvider"],
        repair=bool(prior),
    ))


def produce_image(request, execution, fixed, plan, production):
    try:
        upload_id = generate_image(request, execution, fixed, plan, production=production)
        if upload_id is None:
            return None, None
        upload, _, pixels = read_execution_image(execution, upload_id)
        record = production.record(upload, pixels, plan)
        if "shotId" in production.identity:
            formatted = format_frame(pixels, production.settings.get("frameSize"))
            if formatted is not None:
                if len(formatted) > MAX_IMAGE_BYTES:
                    raise DeliveryError("formatted_image_too_large", retryable=False)
                source = image_file(upload, pixels)
                upload_id = _store_image(execution, plan["viewStep"] + "-formatted", formatted, "image/jpeg")
                upload, _, pixels = read_execution_image(execution, upload_id)
                record.update({**image_file(upload, pixels), "source": source, "formatting": "center_crop_resize"})
        return upload_id, record
    except DeliveryError as exc:
        production.report_failure(request, plan, exc)
        raise


def _reported_image_details(result, prompt):
    details = result.get("production")
    details = details if isinstance(details, dict) else {}
    cost = details.get("cost")
    if not (isinstance(cost, dict) and type(cost.get("amountMinor")) is int
            and 0 <= cost["amountMinor"] <= 10**12 and isinstance(cost.get("currency"), str)
            and re.fullmatch(r"[A-Z]{3}", cost["currency"])):
        cost = None
    fields = (
        ("model", 200, None), ("modelVersion", 200, None), ("providerWorkflowVersion", 200, None),
        ("prompt", 30_000, prompt),
    )
    return {
        **{key: value if isinstance(value := details.get(key), str) and 0 < len(value.strip()) <= limit
           else default for key, limit, default in fields},
        "cost": {"amountMinor": cost["amountMinor"], "currency": cost["currency"]} if cost else None,
        "promptSource": "provider" if isinstance(details.get("prompt"), str)
                        and 0 < len(details["prompt"].strip()) <= 30_000 else "request",
    }


def generate_image(request, execution, fixed, plan, *, production):
    if production.provider == "seedream":
        production.provider_details = {
            "provider": "seedream", "model": "doubao-seedream-5-5", "modelVersion": SEEDREAM_MODEL,
            "prompt": seedream_prompt(fixed, plan), "promptSource": "request",
            "modelVersionSource": "request", "providerWorkflowVersion": None, "cost": None,
        }
        return _generate_seedream(request, execution, fixed, plan)

    step = plan["viewStep"]
    scheduler = configured_scheduler()
    if not scheduler.reserve_provider_request(request.execution_id):
        raise DeliveryError("image_execution_inactive", retryable=False)
    result = _media_request(request, "generate", {
        "projectId": str(request.schedule_id), "taskId": str(request.task_id),
        "executionId": str(request.execution_id), "deadlineAt": request.deadline_at.isoformat(),
        "taskType": request.task_type, "schemaVersion": request.definition_version, "input": fixed,
        "plan": production.media_plan(plan),
    }, key=str(uuid5(request.execution_id, step)))
    files = result.get("files")
    job_id = result.get("jobId")
    try:
        scheduler.register_provider_job(request.execution_id, step, "image-media", job_id)
    except (PlanError, StateConflict) as exc:
        raise DeliveryError("image_media_invalid_job", retryable=False) from exc
    if result.get("status") == "pending":
        return None
    if not isinstance(files, list) or len(files) != 1:
        raise DeliveryError("image_media_invalid_response")
    descriptor = files[0]
    if not isinstance(descriptor, dict):
        raise DeliveryError("image_media_invalid_response")
    size, mime = descriptor.get("sizeBytes"), descriptor.get("contentType")
    if (descriptor.get("slot") != "main" or type(size) is not int or not 0 < size <= MAX_IMAGE_BYTES
            or not isinstance(mime, str) or mime not in FORMATS):
        raise DeliveryError("invalid_reference_image", retryable=False)
    grant = _upload_grant(execution, step, size, mime)
    response = _media_request(request, "upload", {
        "jobId": job_id, "grants": [{"slot": "main", **{key: grant[key] for key in ("method", "url", "headers")}}],
    })
    if response.get("uploaded") is not True:
        raise DeliveryError("image_media_invalid_response")
    read_execution_image(execution, grant["uploadId"])
    details = _reported_image_details(result, plan["instructions"])
    production.provider_details = {
        "provider": "image-media", **details, "modelVersionSource": "provider" if details["modelVersion"] else None,
    }
    return grant["uploadId"]


def _generate_seedream(request, execution, fixed, plan):
    step = plan["viewStep"]
    scheduler = configured_scheduler()
    with decision_lock(execution.pk) as acquired:
        if not acquired:
            raise DeliveryError("seedream_other_worker_active")
        if not scheduler.workflow_is_current(execution.pk):
            raise DeliveryError("image_execution_inactive", retryable=False)
        execution.refresh_from_db(fields=["provider_jobs"])
        if step in execution.provider_jobs:
            upload = execution.uploads.filter(slot=step).first()
            if upload is not None:
                try:
                    with closing(storage_client()) as client:
                        client.head_object(Bucket=upload.bucket, Key=upload.object_key)
                except ClientError as exc:
                    if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 404:
                        raise DeliveryError("image_storage_unavailable") from exc
                except (StorageUnavailable, BotoCoreError) as exc:
                    raise DeliveryError("image_storage_unavailable") from exc
                else:
                    read_upload_image(upload)
                    return str(upload.pk)
            # Seedream returns the image inline. The local submission ID cannot be used to poll Ark.
            raise DeliveryError("seedream_submit_unknown", retryable=False)
        if not settings.SEEDREAM_API_KEY:
            raise DeliveryError("seedream_not_configured", retryable=False)
        if not settings.STUDIO_MEDIA_BUCKET:
            raise DeliveryError("image_storage_unavailable", retryable=False)
        if len(plan["references"]) > SEEDREAM_MAX_REFERENCES:
            raise DeliveryError("seedream_too_many_references", retryable=False)
        if not scheduler.reserve_provider_request(execution.pk):
            raise DeliveryError("image_execution_inactive", retryable=False)
        request_id = str(uuid5(execution.pk, step))
        try:
            scheduler.register_provider_job(execution.pk, step, "seedream", request_id)
        except StateConflict as exc:
            raise DeliveryError("image_execution_inactive", retryable=False) from exc
        raw = seedream_image(request.deadline_at, fixed, plan, request_id=request_id)
        _image_pixels(raw, SEEDREAM_CONTENT_TYPE)
        return _store_image(execution, step, raw, SEEDREAM_CONTENT_TYPE)


def png_bytes(image):
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    raw = buffer.getvalue()
    if not 0 < len(raw) <= MAX_IMAGE_BYTES:
        raise DeliveryError("invalid_reference_image", retryable=False)
    return raw


def _candidate(execution, checkpoint, views):
    uploads = [checkpoint["views"][view] for view in views]
    if len(uploads) == 1:
        return uploads[0]
    images = [read_execution_image(execution, upload)[2] for upload in uploads]
    width = min(1024, max(image.width for image in images))
    height = min(1280, max(image.height for image in images))
    composite = Image.new("RGB", (width * len(images), height), "white")
    for index, image in enumerate(images):
        pane = ImageOps.pad(image, (width, height), Image.Resampling.LANCZOS, color="white")
        composite.paste(pane, (index * width, 0))
    raw = png_bytes(composite)
    slot = f"r{checkpoint.get('round', 0)}-sheet"
    return _store_image(execution, slot, raw, "image/png")


def _store_image(execution, slot, raw, content_type):
    grant = _upload_grant(execution, slot, len(raw), content_type)
    upload = ExecutionUpload.objects.get(pk=grant["uploadId"], execution=execution)
    try:
        with closing(storage_client()) as client:
            client.put_object(Bucket=upload.bucket, Key=upload.object_key, Body=raw,
                              ContentType=upload.content_type, ContentLength=len(raw), IfNoneMatch="*")
    except ClientError as exc:
        if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 412:
            raise DeliveryError("image_storage_unavailable") from exc
    except (StorageUnavailable, BotoCoreError) as exc:
        raise DeliveryError("image_storage_unavailable") from exc
    _, stored, _ = read_execution_image(execution, grant["uploadId"])
    if stored != raw:
        raise DeliveryError("image_upload_conflict", retryable=False)
    return grant["uploadId"]


def carry_upload(execution, upload_id, *, keep_slot=False):
    """Copy an image a held execution produced into the resumed one. Later steps only read current uploads."""
    upload = ExecutionUpload.objects.select_related("execution").get(pk=upload_id)
    if upload.execution_id == execution.pk:
        return str(upload.pk)
    if upload.execution.task_id != execution.task_id:
        raise DeliveryError("review_upload_unavailable", retryable=False)
    raw, _ = read_upload_image(upload)
    # Carried copies never share a slot with images generated in this execution.
    slot = upload.slot if keep_slot else "h-" + upload.slot.removeprefix("h-")
    return _store_image(execution, slot, raw, upload.content_type)


def carried_candidate(execution, checkpoint):
    """Bring the reviewed candidate into this execution so it can be adopted, and describe that copy."""
    candidate = carry_upload(execution, checkpoint["candidateUploadId"], keep_slot=True)
    upload, _, pixels = read_execution_image(execution, candidate)
    record = image_file(upload, pixels)
    if candidate != checkpoint["candidateUploadId"]:
        record["carriedFrom"] = checkpoint["candidateUploadId"]
    return {**checkpoint, "candidateUploadId": candidate,
            "productionCandidateFile": {**checkpoint["productionCandidateFile"], **record}}


def human_issue(view, comment):
    return {"view": view, "source": "human_review", "comment": comment}


def override_context(checkpoint, title):
    """What a person sees when an image review blocks: its verdict and this task's earlier rework."""
    review = checkpoint.get("rawImageReview", checkpoint["review"])
    history = [
        {"source": "image_review", "attempt": item.get("attempt"), "uploadId": item.get("uploadId"),
         "decision": item.get("review", {}).get("decision"), "issues": item.get("review", {}).get("issues") or []}
        for item in checkpoint.get("imageProductionCandidates", ())
    ]
    history += [{"source": "human", **entry} for entry in checkpoint.get("humanDecisions", ())]
    return {
        "title": title, "aiReview": {"decision": review.get("decision"), "issues": review.get("issues") or []},
        "history": history, "previousComment": previous_comment(checkpoint, IMAGE_REVIEW_OVERRIDE),
    }


def override_hold(request, checkpoint, failure, *, subject, title):
    """Suspend a blocked image review for a person's ruling, keeping the original failure."""
    return hold(
        request.execution_id, blocked(checkpoint, failure), IMAGE_REVIEW_OVERRIDE, subject=subject,
        context=override_context(checkpoint, title), round=next_round(checkpoint, IMAGE_REVIEW_OVERRIDE),
    )


def blocked_review(request, inputs, checkpoint, failure, *, subject, title):
    if not human_review.enabled(inputs, "aiReviewOverride"):
        return failure
    return override_hold(request, checkpoint, failure, subject=subject, title=title)


def advance_image_agent(request, checkpoint, agent_request, *, result_key, step_key, version, role, agent_id,
                        prompt, session_name, input_refs=(), failure=None, preserve=(), record_turn=False):
    scope = {"projectId": str(request.schedule_id), "taskId": str(request.task_id),
             "schemaVersion": request.definition_version}
    path = "/internal/v1/agent-runs"
    run_key = f"{result_key}RunId"
    error_code = f"image_{result_key}_failed"
    if run_key not in checkpoint:
        data = {
            **scope, "executionId": str(request.execution_id), "deadlineAt": request.deadline_at.isoformat(),
            "stepKey": step_key, "stepVersion": version, "role": role, "agentId": agent_id, "prompt": prompt,
        }
        if input_refs:
            data["inputRefs"] = input_refs
        data["sessionName"] = session_name
        if preserve:
            data["preserveTurns"] = list(preserve)
        run = agent_request("POST", path, request, data=data)
        return {**checkpoint, run_key: str(run["id"])}
    run = agent_request("GET", f"{path}/{checkpoint[run_key]}", request, params=scope)
    if run["status"] in ("failed", "expired"):
        error = run.get("error") or {}
        if error.get("code") == "invalid_model_output":
            prefix = failure.message if failure else "制作步骤未完成。"
            return Failed(failure.error_code if failure else error_code, prefix + error["detail"][:500])
        if failure:
            return failure
        return Failed(error_code, "The image Agent did not complete.")
    if run["status"] != "succeeded":
        return checkpoint
    result = run["result"]
    if result is None or result["schemaVersion"] != version:
        if failure:
            return Failed(failure.error_code, failure.message + "返回结果不符合格式。")
        return Failed(error_code, "The image Agent returned an unexpected result contract.")
    updated = {**checkpoint, result_key: result["data"]}
    if record_turn:
        updated[f"{result_key}Turn"] = run["turnNo"]
    return updated


def review_image(request, checkpoint, agent_request, *, reviewer, version, prompt, input_refs=()):
    step = f"image-review.{checkpoint.get('round', 0)}"
    if "uncitedImageReview" in checkpoint:
        step += ".recheck"
        prompt += (
            "\n上一轮退回意见没有引用已批准的验收项或列出的明显缺陷。复核同一候选图。"
            "如果存在可用依据，给出对应的可见证据；未发现符合要求的返工项时明确返回 pass。"
        )
    return advance_image_agent(
        request, checkpoint, agent_request, result_key="review",
        step_key=step, version=version, role="image_reviewer", agent_id=reviewer, prompt=prompt, input_refs=input_refs,
        session_name=f"{request.task_id}/image-review",
    )


def adopt_image(execution, upload_id, *, asset_key, kind, title):
    upload = ExecutionUpload.objects.get(pk=upload_id, execution=execution)
    return Completed({"data": {"selectedSlot": upload.slot}, "outputs": [{
        "slot": upload.slot, "assetKey": asset_key, "kind": kind, "title": title, "uploadId": str(upload.pk),
    }]})


def review_repair_issues(checkpoint, views):
    review = checkpoint["review"]
    decision, issues = review.get("decision"), review.get("issues")
    if decision == "pass" and issues == []:
        return []
    if decision != "revise" or checkpoint.get("round") or not isinstance(issues, list):
        return Failed("image_review_needs_confirmation", "Review did not approve this reference image.")
    if not issues or not all(isinstance(issue, dict) and isinstance(issue.get("view"), str) for issue in issues):
        return Failed("image_review_needs_confirmation", "The reviewer did not identify a view to revise.")
    replacements = {issue["view"] for issue in issues}
    if "all" not in replacements and not replacements <= views:
        return Failed("image_review_needs_confirmation", "The reviewer did not identify a view to revise.")
    return issues


def _unquoted(text):
    pairs = {'"': '"', "'": "'", "“": "”", "‘": "’", "「": "」", "『": "』", "`": "`"}
    text = text.strip()
    if len(text) >= 2 and pairs.get(text[0]) == text[-1]:
        text = text[1:-1].strip()
    return text


def cited_image_review(review, approved, defects=IMAGE_REVIEW_DEFECTS):
    """Keep only revise issues that cite an approved check of their view or a listed defect."""
    checks = {view: {_unquoted(check) for check in item["checks"]} for view, item in approved.items()}
    every = set().union(*checks.values())
    issues = [
        issue for issue in review.get("issues") or ()
        if isinstance(issue, dict) and isinstance(issue.get("criterion"), str) and (
            _unquoted(issue["criterion"]) in defects
            or _unquoted(issue["criterion"]) in (every if issue.get("view") == "all" else checks.get(issue.get("view"), ()))
        )
    ]
    # Issues outside the approved checks are not part of this asset's acceptance contract.
    return {**review, "issues": issues} if issues else {"decision": "pass", "issues": []}


def _quote_fragments(quote):
    return [part.strip() for part in re.split(r"\.{3,}|…+", _unquoted(quote)) if part.strip()]


def _covered(text, other):
    """Share of text found in other as runs of at least three characters."""
    blocks = SequenceMatcher(None, text, other, autojunk=False).get_matching_blocks()
    return sum(block.size for block in blocks if block.size >= 3) / max(len(text), 1)


def _normalized_quote(quote):
    return re.sub(r"[\W_]+", "", "".join(_quote_fragments(quote)).casefold())


def _view_text(item):
    return "\n".join([item["prompt"], *item["checks"]])


def _touches_revision(quote, current, previous):
    """Whether the quoted span of the current text overlaps characters the writer changed."""
    changed = set()
    deletions = set()
    for tag, _, _, start, end in SequenceMatcher(None, previous, current, autojunk=False).get_opcodes():
        if tag in ("replace", "insert"):
            changed.update(index for index in range(start, end) if not current[index].isspace())
        elif tag == "delete":
            deletions.add(start)
    fragments = _quote_fragments(quote)
    # Each fragment must leave space for the rest of the ordered quote.
    latest_ends = []
    end = len(current)
    for fragment in reversed(fragments):
        latest_ends.append(end)
        end = current.rfind(fragment, 0, end)
        if end < 0:
            return False

    edits = changed | deletions
    cursor = 0
    for fragment, end in zip(fragments, reversed(latest_ends), strict=True):
        start = current.find(fragment, cursor, end)
        if start < 0:
            return False
        cursor = start + len(fragment)
        while start >= 0:
            if edits.intersection(range(start, start + len(fragment))):
                return True
            start = current.find(fragment, start + 1, end)
    return False


def scoped_recheck_issues(issues, draft, previous_draft, prior_issues):
    """Split recheck issues into ones about unresolved or newly written text, and ones about settled text."""
    previous = {item["view"]: _view_text(item) for item in previous_draft["views"]}
    current = {item["view"]: _view_text(item) for item in draft["views"]}
    kept, dropped = [], []
    for issue in issues:
        quote = "".join(_quote_fragments(issue["quote"]))
        prior = [item for item in prior_issues if item.get("view") == issue["view"]]
        normalized = _normalized_quote(issue["quote"])
        prior_quotes = [_normalized_quote(item["quote"]) for item in prior]
        still_cites_original = any(
            original and (original in normalized or _covered(normalized, original) >= RECHECK_MATCH)
            for original in prior_quotes
        )
        changed = issue["view"] not in previous or _touches_revision(
            issue["quote"], current[issue["view"]], previous[issue["view"]],
        )
        if still_cites_original:
            kept.append(issue)
        elif changed and any(_covered(quote, item.get("change", "")) >= RECHECK_MATCH for item in prior):
            dropped.append({**issue, "dropReason": "implements_previous_change"})
        elif changed:
            kept.append(issue)
        else:
            dropped.append({**issue, "dropReason": "unchanged_text"})
    return kept, dropped


def _matches_prompt_quote(quote, texts):
    pairs = {'"': '"', "'": "'", "“": "”", "‘": "’", "「": "」", "『": "』", "`": "`"}
    if len(quote) >= 2 and pairs.get(quote[0]) == quote[-1]:
        quote = quote[1:-1]
    fragments = [part.strip() for part in re.split(r"\.{3,}|…+", quote) if part.strip()]
    if not fragments:
        return False
    if len(fragments) == 1:
        return any(fragments[0] in text for text in texts)
    current_view = "\n".join(texts)
    cursor = 0
    for fragment in fragments:
        offset = current_view.find(fragment, cursor)
        if offset < 0:
            return False
        cursor = offset + len(fragment)
    return True


def _art_prompt_step(inputs, checkpoint, views, work):
    brief = {
        "views": views,
        "imageReviewIssues": checkpoint.get("repairIssues", []),
        "promptReviewIssues": work.get("issues", []),
    }
    previous = checkpoint.get("previousPrompts", {})
    if previous:
        brief["approvedChecks"] = {view: previous[view]["checks"] for view in views}
    previous_turn = work.get("previousDraftTurn")
    approved_turn = checkpoint.get("approvedDraftTurn")
    preserve = tuple(sorted({turn for turn in (previous_turn, approved_turn) if turn is not None}))
    if previous_turn is not None:
        brief["previousDraftTurn"] = previous_turn
    if approved_turn is not None:
        brief["approvedDraftTurn"] = approved_turn
    if work.get("conflict"):
        brief["upstreamConflict"] = IDEA_PRECEDENCE_REVISION
    instructions = "按固定素材简报与本轮指定视图交付可审查的出图提示词。"
    if checkpoint.get("repairViews"):
        brief["repairCandidateViews"] = [view for view in views if _repair_reference(checkpoint, view)]
        instructions += "repairCandidateViews 对应的最后一张参考图是被退回的该视图，提示词仅修正具体缺陷并保留符合要求的部分。"
    prompt = instructions + "\n" + json.dumps(brief, ensure_ascii=False)
    return prompt, preserve, inputs.get("designReferences", [])


def _validate_art_prompt_views(draft, inputs, checkpoint):
    allowed = {ref["versionId"] for ref in inputs.get("designReferences", ())}
    previous = checkpoint.get("previousPrompts", {})
    for entry in draft["views"]:
        view = entry["view"]
        base = BASE_VIEWS.get(view, "none")
        if entry["baseView"] != base:
            raise ValidationError("The view must use its assigned design reference.")
        if "referenceVersionId" in entry and (base != "none" or entry["referenceVersionId"] not in allowed):
            raise ValidationError("The selected reference is not fixed for this view.")
        if view in previous and (entry["checks"] != previous[view]["checks"]
                                 or entry.get("referenceVersionId") != previous[view].get("referenceVersionId")):
            raise ValidationError("An image repair must keep its approved checks and adopted reference.")


def _advance_asset_prompt_review(request, inputs, checkpoint, views, agent_request):
    work = checkpoint.get("promptWork", {})
    round_no, attempt = checkpoint.get("round", 0), work.get("attempt", 0)
    step = f"asset-prompt.{round_no}.{attempt}"
    agents = inputs["assetPromptAgents"]
    if "draft" not in work:
        prompt, preserve, refs = _art_prompt_step(inputs, checkpoint, views, work)
        progress = advance_image_agent(
            request, work, agent_request, result_key="draft", step_key=f"{step}.write", version=ART_ASSET_PROMPT_V1,
            role="art_director", agent_id=agents["writer"], session_name=f"{request.task_id}/art_director",
            failure=Failed("asset_prompt_writer_failed", "美术总监未完成出图提示词。"),
            prompt=prompt, preserve=preserve, input_refs=refs, record_turn=True,
        )
        return progress if isinstance(progress, Failed) else {**checkpoint, "promptWork": progress}
    try:
        draft = validated(ArtAssetPromptDraft, work["draft"])
        _validate_art_prompt_views(draft, inputs, checkpoint)
    except ValidationError:
        return Failed("invalid_asset_prompt", "生图提示词格式无效。")
    if {item["view"] for item in draft["views"]} != views.keys():
        return Failed("invalid_asset_prompt", "生图提示词没有覆盖本轮指定的全部视图。")
    if "review" not in work:
        review_brief = {"draft": draft, "views": list(views), "imageReviewIssues": checkpoint.get("repairIssues", [])}
        evidence = (
            "仅以本次 draft 的提示词和验收项为返工对象。每条 revise 意见给出 view、"
            "从该视图的 prompt 或 checks 逐字摘录的 quote、以及改法 change。"
            "已经从当前稿删掉的要求无需再提。选一个可用的构图角度本身无需返工，勿新增精确数值。"
        )
        review_brief["previousPromptReviewIssues"] = work.get("issues", [])
        continuity = ASSET_PROMPT_SCOPE + (
            "复审时逐条核对本次提供的上一轮意见，接受能生成同一画面效果的等义表达。"
            "只在当前稿仍有影响成图或验收的实质缺陷时返回 revise。"
            "不得要求换同义词，也不得恢复上一轮要求删除的条件；"
            "若与上一轮意见冲突，必须指出原始 Idea 对该素材的具体要求为何需要恢复该条件。"
            "必要视图和明显影响辨认的缺陷查完后，如只剩措辞偏好，返回 pass。"
        )
        if work.get("conflict"):
            continuity += IDEA_PRECEDENCE_RECHECK
        continuity += (
            "上一轮没有提出、改稿也未改动的原文不再提出。"
            "imageReviewIssues 只用于检查改稿是否修正了成图缺陷，不作为新的验收要求。"
            + IDEA_ATTRIBUTION + (SCOPED_RECHECK if attempt else "")
        )
        review_prompt = (
            "独立检查这组将原样发送给 Seedream 的提示词及验收项。"
            "以固定 Idea、素材用途及本轮视图为准。只拦下会让图片不能用、或让验收项无法从静态图判断的问题。"
            "提示词没有写明原始 Idea 或 visualGuide 规定的画风时返回 revise。"
            "原始 Idea 没要求的精确数值或额外角度是返工项；同义词、语序和措辞偏好不是返工项。"
            "每轮最多三条，逐条简短指出需要修改的文字，每条最多 600 个字符。"
            "只有原始 Idea 与美术规划对同一身份特征互相矛盾时返回 upstream_conflict；"
            "规划写得过细属于可删改的内容。" + evidence + continuity + "\n"
            + json.dumps(review_brief, ensure_ascii=False)
        )
        progress = advance_image_agent(
            request, work, agent_request, result_key="review", step_key=f"{step}.review",
            version=ASSET_PROMPT_REVIEW_V2, role="image_prompt_reviewer", agent_id=agents["reviewer"],
            session_name=f"{request.task_id}/asset-prompt-reviewer",
            failure=Failed("asset_prompt_reviewer_failed", "出图提示词审核未完成。"),
            prompt=review_prompt,
        )
        return progress if isinstance(progress, Failed) else {**checkpoint, "promptWork": progress}
    try:
        review = validated(AssetPromptReviewV2, work["review"])
    except ValidationError:
        return Failed("invalid_asset_prompt_review", "出图提示词审核结果格式无效。")
    approval = {
        **checkpoint,
        "approvedPrompts": {**checkpoint.get("previousPrompts", {}), **{item["view"]: item for item in draft["views"]}},
        "approvedDraftTurn": work["draftTurn"],
    }
    if review["decision"] == "pass":
        return approval
    issues = review["issues"]
    if review["decision"] == "revise":
        source = {item["view"]: [item["prompt"], *item["checks"]] for item in draft["views"]}
        issues = [item for item in issues if _matches_prompt_quote(item["quote"], source.get(item["view"], ()))]
        if not issues:
            return Failed("unverified_asset_prompt_review", "提示词审核没有指出本轮稿件中可核对的返工依据。")
    dropped = []
    if review["decision"] == "revise" and attempt and work.get("previousDraft"):
        issues, dropped = scoped_recheck_issues(issues, draft, work["previousDraft"], work.get("issues", []))
        if not issues:
            # Every remaining objection targets settled text, so the draft is the reviewed result.
            return {**approval, "promptWork": {**work, "droppedIssues": dropped}}
    if attempt < 2:
        # Resolve conflicting requirements against the user's Idea, preserving settled design work.
        return {**checkpoint, "promptWork": {
            "attempt": attempt + 1, "previousDraft": draft, "issues": issues, "previousDraftTurn": work["draftTurn"],
            "conflict": review["decision"] == "upstream_conflict",
            **({"droppedIssues": dropped} if dropped else {}),
        }}
    reason = "asset_prompt_upstream_conflict" if review["decision"] == "upstream_conflict" else "asset_prompt_review_blocked"
    detail = "需要修改美术规划。" if review["decision"] == "upstream_conflict" else "生图提示词复审未通过。"
    changes = [item["change"] for item in issues]
    return Failed(reason, detail + " ".join(changes))


def _human_state(checkpoint):
    """Review outcomes that outlive an automatic rework round."""
    return {key: checkpoint[key] for key in ("frontApproved", "humanDecisions") if key in checkpoint}


def _front_review_due(inputs, checkpoint, generated):
    return (inputs["asset"]["kind"] == "character" and human_review.enabled(inputs, "characterFront")
            and "front" in generated and "side" not in generated and not checkpoint.get("frontApproved"))


def _front_hold(request, inputs, checkpoint):
    front = checkpoint["approvedPrompts"]["front"]
    return hold(
        request.execution_id, checkpoint, CHARACTER_FRONT,
        subject={"uploadId": checkpoint["views"]["front"], "assetKey": inputs["asset"]["assetKey"]},
        context={"title": inputs["asset"]["title"], "prompt": front["prompt"], "checks": list(front["checks"]),
                 "previousComment": previous_comment(checkpoint, CHARACTER_FRONT)},
        round=next_round(checkpoint, CHARACTER_FRONT),
    )


def _resume_front(execution, review, checkpoint):
    front = carry_upload(execution, checkpoint["views"]["front"])
    rest = {key: value for key, value in checkpoint.items()
            if key not in ("repairViews", "repairIssues", "promptViews")}
    if review.decision == "approve":
        # The approved upload is the fixed reference for the side and back views.
        return {**rest, "views": {**checkpoint["views"], "front": front}, "frontApproved": True}
    # The art director revises only the front prompt in its session; the new front is held again.
    rest = {key: value for key, value in rest.items() if key not in ("approvedPrompts", "promptWork", "views")}
    return {
        **rest, "previousPrompts": checkpoint["approvedPrompts"], "promptViews": ["front"],
        "repairIssues": [human_issue("front", review.comment)], "repairViews": {"front": front}, "views": {},
    }


def _resume_override(execution, views, review, checkpoint):
    if review.decision == "keep_blocked":
        return keep_blocked(execution.pk, review, checkpoint)
    ruling = {"reviewId": str(review.pk), "round": review.round, "decision": review.decision, "comment": review.comment}
    checkpoint = {key: value for key, value in checkpoint.items() if key != BLOCKED}
    if review.decision == "force_adopt":
        return {**carried_candidate(execution, checkpoint), "candidateDecision": ruling}
    # A redo is one more directed rework; an approved front stays the fixed reference.
    replacements = set(views) - ({"front"} if checkpoint.get("frontApproved") else set())
    issues = ([human_issue("all", review.comment)] if replacements == set(views)
              else [human_issue(view, review.comment) for view in views if view in replacements])
    current = {view: carry_upload(execution, upload) for view, upload in checkpoint["views"].items()}
    return {
        "approvedDraftTurn": checkpoint["approvedDraftTurn"], "previousPrompts": checkpoint["approvedPrompts"],
        **production_repair({**checkpoint, "candidateDecision": ruling}), **_human_state(checkpoint),
        "round": 1, "repairIssues": issues,
        "repairViews": {view: upload for view, upload in current.items() if view in replacements},
        "views": {view: upload for view, upload in current.items() if view not in replacements},
    }


def _resume_review(execution, views, checkpoint):
    review, checkpoint = consume(checkpoint)
    if review.kind == CHARACTER_FRONT:
        return _resume_front(execution, review, checkpoint)
    return _resume_override(execution, views, review, checkpoint)


def _adopt(execution, asset, checkpoint):
    adopted = adopt_image(execution, checkpoint["candidateUploadId"], asset_key=asset["assetKey"],
                          kind=asset["kind"], title=asset["title"])
    adopted.output["data"]["imageProduction"] = production_result(checkpoint)
    return adopted


def advance_global_visual_asset(request, inputs, checkpoint, agent_request):
    execution = Execution.objects.select_related("task").get(pk=request.execution_id)
    asset = inputs["asset"]
    views = _views(asset)
    if HOLD in checkpoint:
        return _resume_review(execution, views, checkpoint)
    if "approvedPrompts" not in checkpoint:
        provider = checkpoint.get("imageProvider", configured_image_provider())
        if not image_provider_ready(provider):
            return Failed("image_media_unconfigured", "图片制作需要已授权的图片提供方。")
        if not checkpoint:
            return {"imageProvider": provider}
        remaining = {view: description for view, description in views.items() if view not in checkpoint.get("views", {})}
        if "promptViews" in checkpoint:
            remaining = {view: remaining[view] for view in checkpoint["promptViews"]}
        return _advance_asset_prompt_review(request, inputs, checkpoint, remaining, agent_request)
    if "candidateUploadId" not in checkpoint:
        generated = checkpoint.get("views", {})
        if _front_review_due(inputs, checkpoint, generated):
            return _front_hold(request, inputs, checkpoint)
        for view in views:
            if view not in generated:
                upload, report = _generate(request, execution, inputs, checkpoint, view)
                if upload is None:
                    return checkpoint
                return {**add_image_record(checkpoint, report), "views": {**generated, view: upload}}
        candidate = _candidate(execution, checkpoint, views)
        upload, _, pixels = read_execution_image(execution, candidate)
        checkpoint = {**checkpoint, "productionCandidateFile": image_file(upload, pixels)}
        return {**checkpoint, "candidateUploadId": candidate}
    if "productionCheck" not in checkpoint:
        used = {entry.get("referenceVersionId") for entry in checkpoint["approvedPrompts"].values()}
        return advance_production_check(
            request, inputs, checkpoint, agent_request, advance_image_agent,
            prompt="检查实际素材的各视图。以已经批准的提示词和验收项为准；说明影响复用的一致性问题。",
            refs=[ref for ref in inputs.get("designReferences", ()) if ref["versionId"] in used],
        )
    art_checks = asset["kind"] == "character"
    defects = ART_IMAGE_REVIEW_DEFECTS if art_checks else IMAGE_REVIEW_DEFECTS
    if "review" not in checkpoint:
        criteria = "依据固定输入的 imageReviewChecks 审核候选。只采用其中经审核的可见验收项。"
        criteria += (
            "每条返工意见对应一条未满足的验收项，或列出的明显缺陷。"
            "核对画风时，以固定输入 imageReviewPrompts 中对应视图的已审提示词为准。"
            "acceptance 不得比原验收项更严格。"
            "每条意见的 criterion 逐字填写该视图未满足的一条 imageReviewChecks，"
            "或填写以下缺陷之一：" + "、".join(defects) + "。不对应任何一项的问题不要提出。"
        )
        if art_checks:
            criteria += "对照正面检查侧、背面造型、服装和配色。只标出有问题的视图；正面基准有问题时标 front。"
        if len(views) > 1:
            criteria += ("审核输入可能附有各视图原图。按图片的上传编号与 imageReviewViewUploads 对照。"
                         "拼版用于核对各栏一致性，若该视图原图已附，细节以对应原图为准。")
        return review_image(
            request, checkpoint, agent_request, reviewer=inputs["assetPromptAgents"]["reviewer"],
            version=GLOBAL_IMAGE_REVIEW_V2,
            prompt="请检查随请求提供的候选图片，按固定素材要求给出结论。" + criteria
                   + "允许返工的视图：" + ", ".join(views) + "，全部返工用 all。",
        )
    if checkpoint.get("candidateDecision", {}).get("decision") == "force_adopt":
        return _adopt(execution, asset, checkpoint)
    subject = {"uploadId": checkpoint["candidateUploadId"], "assetKey": asset["assetKey"]}
    if checkpoint["review"].get("decision") == "revise":
        raw = checkpoint["review"]
        scoped = cited_image_review(raw, checkpoint["approvedPrompts"], defects)
        if scoped["decision"] == "pass":
            if "uncitedImageReview" in checkpoint:
                return blocked_review(request, inputs, checkpoint, Failed(
                    "image_review_unverified", "成图复核未提供可核对的退回依据。",
                ), subject=subject, title=asset["title"])
            return {
                **{key: value for key, value in checkpoint.items() if key not in ("review", "reviewRunId")},
                "uncitedImageReview": raw,
            }
        checkpoint = {**checkpoint, "rawImageReview": raw}
        checkpoint = {**checkpoint, "review": scoped}
    issues = review_repair_issues(checkpoint, views.keys())
    if not isinstance(issues, Failed) and checkpoint.get("frontApproved") and any(
        issue["view"] in ("front", "all") for issue in issues
    ):
        # A person fixed the front, so the image reviewer cannot send it back on its own.
        issues = APPROVED_FRONT_FLAGGED
    if isinstance(issues, Failed):
        return blocked_review(request, inputs, checkpoint, issues, subject=subject, title=asset["title"])
    if not issues:
        return _adopt(execution, asset, checkpoint)
    replacements = {issue["view"] for issue in issues}
    if "all" in replacements:
        replacements = set(views)
    if "front" in replacements:
        replacements.update(("side", "back"))
    if "overview" in replacements and "reverse" in views:
        replacements.add("reverse")
    return {
        "approvedDraftTurn": checkpoint["approvedDraftTurn"], "previousPrompts": checkpoint["approvedPrompts"],
        **production_repair(checkpoint), **_human_state(checkpoint),
        "round": 1, "repairIssues": issues,
        "repairViews": {view: upload for view, upload in checkpoint["views"].items() if view in replacements},
        "views": {view: upload for view, upload in checkpoint["views"].items() if view not in replacements},
    }
