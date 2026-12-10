"""Generate, review, and adopt private production images."""

import json
import re
from base64 import b64encode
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
    ASSET_PROMPT_REVIEW_V1, ASSET_PROMPT_REVIEW_V2, AssetPromptDraft, AssetPromptReview, AssetPromptReviewV2, validated,
)
from media.models import ExecutionUpload
from media.storage import StorageUnavailable, UploadConflict, storage_client
from media.uploads import authorize_upload
from production.seedream import SEEDREAM_CONTENT_TYPE, SEEDREAM_MAX_REFERENCES, seedream_image
from scheduler.locks import decision_lock
from scheduler.models import Execution
from scheduler.service import StateConflict
from scheduler.tasks import Completed, Failed, PlanError
from scheduler.worker import DeliveryError, configured_scheduler


MAX_IMAGE_PIXELS = 16_000_000
FORMATS = {"image/png": "PNG", "image/jpeg": "JPEG", "image/webp": "WEBP"}
VIEWS = {
    "front": "正面全身，平视，直立，自然姿态。四肢、头发、服饰和配件完整入镜，中性背景。",
    "side": "标准侧面全身，严格保持参考图中的人物、体型、比例、服饰和配件，镜头平视。",
    "back": "标准背面全身，严格保持参考图中的人物、体型、比例、服饰和配件，镜头平视。",
    "overview": "交代场景全貌。室内优先斜俯视，室外使用能展示布局的高位全景。明确入口、通道、关键陈设的相对位置。",
    "prop": "清楚展示道具的外形、材质、比例及剧情所需的辨识特征。",
}
REVIEW_CRITERIA = {
    "character": "自左至右核查正、侧、背三栏。检查姿态、体型、发型、服饰、随身物件及左右位置是否一致。",
    "scene": "检查入口、通道、关键陈设和人物动线是否符合既定布局。有反向视图时核查空间关系一致性。",
    "prop": "核对道具形状、材质、比例以及剧情要求能辨认的细节。",
}
ASSET_PROMPT_REVIEW_POLICY = "fixed-idea"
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


def _generate(request, execution, inputs, checkpoint, view, instruction):
    attempt = checkpoint.get("round", 0)
    step = f"r{attempt}-{view}"
    refs = []
    reference_view = {"side": "front", "back": "front", "reverse": "overview"}.get(view)
    reference_id = checkpoint.get("views", {}).get(reference_view)
    if reference_id:
        source, raw, _ = read_execution_image(execution, reference_id)
        refs.append({"view": reference_view, "contentType": source.content_type,
                     "base64": b64encode(raw).decode()})
    if not reference_id and (prior := checkpoint.get("repairViews", {}).get(view)):
        source, raw, _ = read_execution_image(execution, prior)
        refs.append({"view": view, "contentType": source.content_type, "base64": b64encode(raw).decode()})
    if approved := checkpoint.get("approvedPrompts"):
        plan = {"viewStep": step, "view": view, "instructions": approved[view]["prompt"], "references": refs}
        return _generate_seedream(request, execution, {}, plan)
    if issues := [issue for issue in checkpoint.get("repairIssues", []) if issue["view"] in (view, "all")]:
        instruction += "\n仅修正本轮审核指出的问题。\n" + json.dumps(issues, ensure_ascii=False)
    fixed = {key: inputs[key] for key in ("episodeNumber", "asset", "visualGuide") if key in inputs}
    plan = {"viewStep": step, "view": view, "instructions": instruction, "references": refs}
    return generate_image(request, execution, fixed, plan)


def generate_image(request, execution, fixed, plan):
    providers = {job["provider"] for job in execution.provider_jobs.values()}
    if "seedream" in providers or (settings.SEEDREAM_IMAGES and not providers):
        return _generate_seedream(request, execution, fixed, plan)

    step = plan["viewStep"]
    scheduler = configured_scheduler()
    if not scheduler.reserve_provider_request(request.execution_id):
        raise DeliveryError("image_execution_inactive", retryable=False)
    result = _media_request(request, "generate", {
        "projectId": str(request.schedule_id), "taskId": str(request.task_id),
        "executionId": str(request.execution_id), "deadlineAt": request.deadline_at.isoformat(),
        "taskType": request.task_type, "schemaVersion": request.definition_version, "input": fixed, "plan": plan,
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


def advance_image_agent(request, checkpoint, agent_request, *, result_key, step_key, version, role, agent_id,
                        prompt, input_refs=(), failure=None, session_name=None):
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
        if session_name:
            data["sessionName"] = session_name
        run = agent_request("POST", path, request, data=data)
        return {**checkpoint, run_key: str(run["id"])}
    run = agent_request("GET", f"{path}/{checkpoint[run_key]}", request, params=scope)
    if run["status"] in ("failed", "expired"):
        if failure and (run.get("error") or {}).get("code") == "invalid_model_output":
            return Failed(failure.error_code, failure.message + "返回结果不符合格式。")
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
    return {**checkpoint, result_key: result["data"]}


def review_image(request, checkpoint, agent_request, *, reviewer, version, prompt, input_refs=()):
    return advance_image_agent(
        request, checkpoint, agent_request, result_key="review",
        step_key=f"image-review.{checkpoint.get('round', 0)}", version=version, role="image_reviewer",
        agent_id=reviewer, prompt=prompt, input_refs=input_refs,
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


def _advance_asset_prompt_review(request, inputs, checkpoint, views, agent_request):
    work = checkpoint.get("promptWork", {})
    review_version = checkpoint.get("promptReviewVersion", ASSET_PROMPT_REVIEW_V1)
    require_evidence = review_version == ASSET_PROMPT_REVIEW_V2
    fixed_idea_review = checkpoint.get("promptReviewPolicy") == ASSET_PROMPT_REVIEW_POLICY
    round_no, attempt = checkpoint.get("round", 0), work.get("attempt", 0)
    step = f"asset-prompt.{round_no}.{attempt}"
    agents = inputs["assetPromptAgents"]
    if "draft" not in work:
        brief = {
            "views": views, "previousApprovedViews": checkpoint.get("previousPrompts", {}),
            "imageReviewIssues": checkpoint.get("repairIssues", []),
            "previousDraft": work.get("previousDraft"), "promptReviewIssues": work.get("issues", []),
        }
        revision = (
            "改稿时按原始 Idea 重写涉及的要求，只保留用户要求和画面可见的特征。"
            "删去原始 Idea 未要求的精确尺寸、色号、亮边和折痕数量。"
            "普通道具选一个能看清特征的角度，角度作为构图指令即可。"
        ) if require_evidence else ""
        if fixed_idea_review:
            revision = ASSET_PROMPT_SCOPE + (
                "成图返修以已批准稿为起点，保留符合要求的造型和构图，用明确、可见的描述修正实际缺陷。"
                "改稿同时核对完整提示词和验收项，删掉超出原始 Idea 的硬性条件，不从历史稿补回。"
            )
        progress = advance_image_agent(
            request, work, agent_request, result_key="draft", step_key=f"{step}.write", version="asset-prompt-v1",
            role="image_producer", agent_id=agents["writer"],
            session_name=f"{request.execution_id}/asset-prompt-writer" if require_evidence else None,
            failure=Failed("asset_prompt_writer_failed", "出图提示词编写未完成。"),
            prompt="为指定视图编写将原样发送给 Seedream 的完整提示词和静态图验收项。"
                   "原始 Idea 的要求优先。只处理 views 中的视图。"
                   "把美术规划里的精确色号、尺寸和局部高光写成可见的外观描述，除非原始 Idea 明确要求测量。"
                   "侧面和背面沿用正面参考，反向沿用主视角。"
                   "若有返工意见，将适用的改动写入完整提示词。" + revision + "\n" + json.dumps(brief, ensure_ascii=False),
        )
        return progress if isinstance(progress, Failed) else {**checkpoint, "promptWork": progress}
    try:
        draft = validated(AssetPromptDraft, work["draft"])
    except ValidationError:
        return Failed("invalid_asset_prompt", "生图提示词格式无效。")
    if {item["view"] for item in draft["views"]} != views.keys():
        return Failed("invalid_asset_prompt", "生图提示词没有覆盖本轮指定的全部视图。")
    if "review" not in work:
        reviewer_session = checkpoint.get("promptReviewSession")
        review_brief = {"draft": draft, "views": list(views), "imageReviewIssues": checkpoint.get("repairIssues", [])}
        evidence = (
            "仅以本次 draft 的提示词和验收项为返工对象。每条 revise 意见给出 view、"
            "从该视图的 prompt 或 checks 逐字摘录的 quote、以及改法 change。"
            "已经从当前稿删掉的要求无需再提。选一个可用的构图角度本身无需返工，勿新增精确数值。"
        ) if require_evidence else ""
        continuity = (
            "复审时对照上一轮意见检查改稿，已解决的问题无需再次提出。"
            "返工结论只依据本次 draft 中可核对的实质问题。"
        ) if reviewer_session else ""
        if fixed_idea_review:
            review_brief["previousPromptReviewIssues"] = work.get("issues", [])
            continuity = ASSET_PROMPT_SCOPE + (
                "复审时逐条核对本次提供的上一轮意见，接受能生成同一画面效果的等义表达。"
                "只在当前稿仍有影响成图或验收的实质缺陷时返回 revise。"
                "不得要求换同义词，也不得恢复上一轮要求删除的条件；"
                "若与上一轮意见冲突，必须指出原始 Idea 对该素材的具体要求为何需要恢复该条件。"
                "必要视图和明显影响辨认的缺陷查完后，如只剩措辞偏好，返回 pass。"
            )
        progress = advance_image_agent(
            request, work, agent_request, result_key="review", step_key=f"{step}.review",
            version=review_version, role="image_prompt_reviewer", agent_id=agents["reviewer"],
            session_name=reviewer_session,
            failure=Failed("asset_prompt_reviewer_failed", "出图提示词审核未完成。"),
            prompt="独立检查这组将原样发送给 Seedream 的提示词及验收项。"
                   "以固定 Idea、素材用途及本轮视图为准。原始 Idea 没要求的精确数值或额外角度是返工项。"
                   "逐条简短指出需要修改的文字，每条最多 600 个字符。"
                   "若要求必须先修改美术规划，返回 upstream_conflict。" + evidence + continuity + "\n"
                   + json.dumps(review_brief, ensure_ascii=False),
        )
        return progress if isinstance(progress, Failed) else {**checkpoint, "promptWork": progress}
    try:
        review = validated(AssetPromptReviewV2 if require_evidence else AssetPromptReview, work["review"])
    except ValidationError:
        return Failed("invalid_asset_prompt_review", "出图提示词审核结果格式无效。")
    if review["decision"] == "pass":
        approved = {**checkpoint.get("previousPrompts", {}), **{item["view"]: item for item in draft["views"]}}
        return {**checkpoint, "approvedPrompts": approved}
    issues = review["issues"]
    if require_evidence and review["decision"] == "revise":
        source = {item["view"]: [item["prompt"], *item["checks"]] for item in draft["views"]}
        issues = [item for item in issues if _matches_prompt_quote(item["quote"], source.get(item["view"], ()))]
        if not issues:
            return Failed("unverified_asset_prompt_review", "提示词审核没有指出本轮稿件中可核对的返工依据。")
    revision_limit = 2 if fixed_idea_review and round_no else 1
    if review["decision"] == "revise" and attempt < revision_limit:
        return {**checkpoint, "promptWork": {"attempt": attempt + 1, "previousDraft": draft, "issues": issues}}
    reason = "asset_prompt_upstream_conflict" if review["decision"] == "upstream_conflict" else "asset_prompt_review_blocked"
    detail = "需要修改美术规划。" if review["decision"] == "upstream_conflict" else "生图提示词复审未通过。"
    changes = [item["change"] for item in issues] if require_evidence else issues
    return Failed(reason, detail + " ".join(changes))


def advance_global_visual_asset(request, inputs, checkpoint, agent_request):
    execution = Execution.objects.select_related("task").get(pk=request.execution_id)
    asset = inputs["asset"]
    views = _views(asset)
    if "assetPromptAgents" in inputs and "approvedPrompts" not in checkpoint:
        if not settings.SEEDREAM_IMAGES or not settings.SEEDREAM_API_KEY:
            return Failed("asset_prompt_seedream_unavailable", "关键素材提示词审核需要配置 Seedream。")
        if not checkpoint:
            return {
                "promptReviewVersion": ASSET_PROMPT_REVIEW_V2,
                "promptReviewPolicy": ASSET_PROMPT_REVIEW_POLICY,
                "promptReviewSession": f"{request.execution_id}/asset-prompt-reviewer",
            }
        remaining = {view: description for view, description in views.items() if view not in checkpoint.get("views", {})}
        return _advance_asset_prompt_review(request, inputs, checkpoint, remaining, agent_request)
    if "candidateUploadId" not in checkpoint:
        generated = checkpoint.get("views", {})
        for view, instruction in views.items():
            if view not in generated:
                upload = _generate(request, execution, inputs, checkpoint, view, instruction)
                if upload is None:
                    return checkpoint
                return {**checkpoint, "views": {**generated, view: upload}}
        return {**checkpoint, "candidateUploadId": _candidate(execution, checkpoint, views)}
    if "review" not in checkpoint:
        criteria = ("依据固定输入的 imageReviewChecks 审核候选。只采用其中经审核的可见验收项。"
                    if "approvedPrompts" in checkpoint else REVIEW_CRITERIA[asset["kind"]])
        return review_image(
            request, checkpoint, agent_request, reviewer=inputs["imageReviewer"], version="global-image-review-v1",
            prompt="请检查随请求提供的候选图片，按固定素材要求给出结论。" + criteria
                   + "允许返工的视图：" + ", ".join(views) + "，全部返工用 all。",
        )
    issues = review_repair_issues(checkpoint, views.keys())
    if isinstance(issues, Failed):
        return issues
    if not issues:
        return adopt_image(execution, checkpoint["candidateUploadId"], asset_key=asset["assetKey"],
                           kind=asset["kind"], title=asset["title"])
    replacements = {issue["view"] for issue in issues}
    if "all" in replacements:
        replacements = set(views)
    if "front" in replacements:
        replacements.update(("side", "back"))
    if "overview" in replacements and "reverse" in views:
        replacements.add("reverse")
    return {
        **{key: checkpoint[key] for key in ("promptReviewVersion", "promptReviewSession", "promptReviewPolicy")
           if key in checkpoint},
        **({"previousPrompts": checkpoint["approvedPrompts"]} if "approvedPrompts" in checkpoint else {}),
        "round": 1, "repairIssues": issues,
        "repairViews": {view: upload for view, upload in checkpoint["views"].items() if view in replacements},
        "views": {view: upload for view, upload in checkpoint["views"].items() if view not in replacements},
    }
