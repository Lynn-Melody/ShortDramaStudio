"""Compose, generate, and review the adopted first frame of a cut."""

import json
from base64 import b64encode

from django.conf import settings
from rest_framework.exceptions import ValidationError

from contracts.agent_platform_v1 import MAX_REVIEW_IMAGE_BYTES, MAX_REVIEW_IMAGES_BYTES
from contracts.production_v1 import SHOT_DESIGN, ShotDesign, ShotImageDirection, production_asset_key, validated
from media.models import AssetVersion, ExecutionUpload
from scheduler.models import Dispatch, DispatchKind, Execution, ExecutionState
from scheduler.tasks import Completed, Failed
from scheduler.worker import DeliveryError

from .global_visual_workflow import (
    adopt_image, advance_image_agent, generate_image, png_bytes, produce_image, read_execution_image, read_upload_image,
    review_image,
    review_repair_issues,
)
from .image_production import (
    ImageProduction, add_image_record, advance_production_check, configured_image_provider, production_repair,
    production_result,
)
from .seedream import SEEDREAM_MAX_REFERENCES


CHARACTER_VIEWS = ("front", "side", "back")
INVALID_REFERENCE = Failed("invalid_shot_image_reference", "A selected reference or view is not fixed for this shot.")
REVIEW_BUDGET_EXCEEDED = Failed("shot_image_review_budget", "The fixed references and candidate exceed the image review budget.")


def _fixed_versions(project_id, refs):
    versions = {
        str(version.pk): version
        for version in AssetVersion.objects.select_related("asset", "upload__execution__task").filter(
            asset__project_id=project_id, upload__execution__task__schedule_id=project_id,
            pk__in=[ref["versionId"] for ref in refs],
        )
    }
    for ref in refs:
        version = versions.get(ref["versionId"])
        if version is None or (version.asset.asset_key, version.asset.kind) != (ref["assetKey"], ref["kind"]):
            return None
    candidates = set(Dispatch.objects.filter(
        execution_id__in=[version.upload.execution_id for version in versions.values()],
        kind=DispatchKind.MANAGED, payload__name="global_visual_asset", execution__state=ExecutionState.SUCCEEDED,
    ).values_list("execution_id", "payload__checkpoint__candidateUploadId"))
    return {
        ref["assetKey"]: (ref, versions[ref["versionId"]], _allowed_views(versions[ref["versionId"]], candidates))
        for ref in refs
    }


def _allowed_views(version, candidates):
    upload = version.upload
    if (version.asset.kind == "character" and upload.execution.task.task_type == "character_asset"
            and upload.slot in ("r0-sheet", "r1-sheet") and (upload.execution_id, str(upload.pk)) in candidates):
        return CHARACTER_VIEWS
    return ("whole",)


def _direction(request, checkpoint, agent_request, agents, fixed):
    palette = [{**ref, "title": version.title, "views": views} for ref, version, views in fixed.values()]
    reference_limit = f"本镜最多选 {SEEDREAM_MAX_REFERENCES - 1} 张参考图。" if settings.SEEDREAM_IMAGES else ""
    return advance_image_agent(
        request, checkpoint, agent_request, result_key="direction", step_key="shot-image.compose",
        version="shot-composition-v2", role="storyboard_director", agent_id=agents["director"],
        input_refs=[item[0] for item in fixed.values()][:100] if agents.get("readReferences") else (),
        prompt="依据固定镜头和视觉规范，交付可直接用于出图的首帧 prompt。写清机位、人物及道具位置和动作起点。"
               "从以下固定素材中选本镜所需的 assetKey、versionId 和列表内的 view。"
               "人物三视图选 front、side 或 back，单图选 whole。同一素材最多选一个视角。"
               + reference_limit + "\n" + json.dumps(palette, ensure_ascii=False),
    )


def _design(request, inputs, checkpoint, agent_request, fixed):
    agents = inputs["shotImageAgents"]
    episode, shot = inputs["episodeNumber"], inputs["shotNumber"]
    palette = [{"assetKey": key, "versionId": ref["versionId"], "views": views}
               for key, (ref, _, views) in fixed.items()]
    prompt = (
        "交付当前固定镜头的完整设计。图片 prompt 描述可见起始画面，videoPrompt 写出运动、表演与承接。"
        "普通镜从下列已采用素材选择最多九张实际参考图，每项仅选一个可用视角。"
        "续拍镜说明实际交接帧应体现的状态，references 留空。\n"
        + json.dumps(palette, ensure_ascii=False)
    )
    previous = checkpoint.get("previousDirectionTurn")
    if previous is not None:
        prompt += (
            f"\n定向返工。沿用第 {previous} 轮设计，只修正下列审核问题，提交完整设计。\n"
            + json.dumps(checkpoint["repairIssues"], ensure_ascii=False)
        )
    return advance_image_agent(
        request, checkpoint, agent_request, result_key="direction",
        step_key=f"shot-design.{checkpoint.get('round', 0)}",
        version=SHOT_DESIGN, role="storyboard_director", agent_id=agents["director"],
        session_name=f"{request.schedule_id}/storyboard/{episode}/{shot}",
        input_refs=[ref for ref, _, _ in fixed.values()][:100] if agents.get("readReferences") else (),
        prompt=prompt, preserve=() if previous is None else (previous,), record_turn=True,
    )


def _selected_images(direction, fixed):
    images = []
    for ref in direction["references"]:
        entry = fixed.get(ref["assetKey"])
        if entry is None or ref["versionId"] != entry[0]["versionId"] or ref["view"] not in entry[2]:
            return None
        images.append((ref, entry[0], entry[1]))
    return images


def _review_fits(selected, candidate_bytes):
    sizes = [candidate_bytes, *(version.upload.size_bytes for _, _, version in selected)]
    return all(0 < size <= MAX_REVIEW_IMAGE_BYTES for size in sizes) and sum(sizes) <= MAX_REVIEW_IMAGES_BYTES


def _media_references(selected, remaining):
    images = []
    for ref, _, version in selected:
        raw, pixels = read_upload_image(version.upload)
        mime = version.upload.content_type
        if ref["view"] != "whole":
            width, remainder = divmod(pixels.width, len(CHARACTER_VIEWS))
            if remainder or width < 2:
                raise DeliveryError("invalid_character_three_view", retryable=False)
            left = width * CHARACTER_VIEWS.index(ref["view"])
            raw = png_bytes(pixels.crop((left, 0, left + width, pixels.height)))
            mime = "image/png"
        remaining -= len(raw)
        if remaining < 0:
            raise DeliveryError("shot_image_reference_budget", retryable=False)
        images.append({**ref, "contentType": mime, "base64": b64encode(raw).decode()})
    return images


def _generate_frame(request, execution, inputs, checkpoint, direction, selected):
    prompt = direction["prompt"]
    remaining = MAX_REVIEW_IMAGES_BYTES
    previous_reference = []
    if previous := checkpoint.get("previousUploadId"):
        upload, raw, _ = read_execution_image(execution, previous)
        remaining -= len(raw)
        previous_reference = [{"view": "frame", "contentType": upload.content_type, "base64": b64encode(raw).decode()}]
        if "imageProduction" in inputs:
            previous_reference[0]["uploadId"] = str(upload.pk)
        if "shotDesignContext" in inputs:
            prompt += "\n最后一张参考图是需要修正的上一版候选。按本轮新提示修正画面，保留符合要求的部分。"
        else:
            prompt += "\n只修正审核提出的问题，保持原首帧设计。\n" + json.dumps(checkpoint["repairIssues"], ensure_ascii=False)
    references = _media_references(selected, remaining) + previous_reference
    fixed = {key: inputs[key] for key in ("episodeNumber", "shotNumber", "shot", "visualGuide", "assets")}
    plan = {
        "viewStep": f"r{checkpoint.get('round', 0)}-frame", "view": "frame", "instructions": prompt,
        "references": references,
    }
    if policy := inputs.get("imageProduction"):
        identity = {"shotId": inputs["shotDesignContext"]["identity"]["shotId"]}
        production = ImageProduction(
            policy, identity, checkpoint.get("round", 0), checkpoint["imageProvider"], repair=bool(previous_reference),
        )
        return produce_image(request, execution, fixed, plan, production)
    return generate_image(request, execution, fixed, plan), None


def advance_shot_image(request, inputs, checkpoint, agent_request):
    fixed = _fixed_versions(request.schedule_id, inputs["assets"])
    if fixed is None:
        return INVALID_REFERENCE
    design_context = inputs.get("shotDesignContext")
    if "direction" not in checkpoint:
        if design_context:
            return _design(request, inputs, checkpoint, agent_request, fixed)
        return _direction(request, checkpoint, agent_request, inputs["shotImageAgents"], fixed)
    try:
        direction = validated(ShotDesign if design_context else ShotImageDirection, checkpoint["direction"])
    except ValidationError:
        return Failed("invalid_shot_image_direction", "The storyboard director returned an invalid shot design.")
    design = {**direction, **design_context["identity"]} if design_context else None
    if design_context and inputs["shot"]["transition"] == "continue":
        if direction["references"]:
            return INVALID_REFERENCE
        return Completed({"data": {"design": design}, "outputs": []})
    selected = _selected_images(direction, fixed)
    if selected is None:
        return INVALID_REFERENCE
    if not _review_fits(selected, 1):
        return REVIEW_BUDGET_EXCEEDED

    execution = Execution.objects.select_related("task").get(pk=request.execution_id)
    if "candidateUploadId" not in checkpoint:
        if inputs.get("imageProduction") and "imageProvider" not in checkpoint:
            return {**checkpoint, "imageProvider": configured_image_provider()}
        upload_id, report = _generate_frame(request, execution, inputs, checkpoint, direction, selected)
        if not upload_id:
            return checkpoint
        checkpoint = add_image_record(checkpoint, report)
        if report is not None:
            checkpoint["productionCandidateFile"] = {
                key: report[key] for key in ("uploadId", "objectKey", "contentType", "width", "height")
            }
        return {**checkpoint, "candidateUploadId": upload_id}
    if "review" not in checkpoint:
        upload = ExecutionUpload.objects.get(pk=checkpoint["candidateUploadId"], execution=execution)
        if not _review_fits(selected, upload.size_bytes):
            return REVIEW_BUDGET_EXCEEDED
        if "imageProductionRecords" in checkpoint and "productionCheck" not in checkpoint:
            return advance_production_check(
                request, inputs, checkpoint, agent_request, advance_image_agent,
                prompt="核对实际首帧的角色一致性、固定参考图、服饰、场景道具、构图和动作起点。\n"
                       + json.dumps({key: direction[key] for key in ("prompt", "references")}, ensure_ascii=False),
                refs=[ref for _, ref, _ in selected],
            )
        return review_image(
            request, checkpoint, agent_request, reviewer=inputs["shotImageAgents"]["reviewer"],
            version="shot-image-review-v1", input_refs=[ref for _, ref, _ in selected],
            prompt="核对候选图的机位、人物造型和站位、场景布局、道具位置及动作起点是否符合固定镜头及首帧提示。"
                   "对照固定参考图，人物拼版从左到右是 front、side、back。"
                   "返工使用视图 frame 并写清画面位置、可观察证据和通过条件。\n"
                   + json.dumps({key: direction[key] for key in ("prompt", "references")}, ensure_ascii=False),
        )
    issues = review_repair_issues(checkpoint, {"frame"})
    if isinstance(issues, Failed):
        return issues
    if not issues:
        episode, shot = inputs["episodeNumber"], inputs["shotNumber"]
        adopted = adopt_image(
            execution, checkpoint["candidateUploadId"], asset_key=production_asset_key(episode, "image", shot_number=shot),
            kind="image", title=f"第 {episode} 集第 {shot} 镜首帧",
        )
        if design:
            adopted.output["data"]["design"] = design
        if "imageProductionRecords" in checkpoint:
            adopted.output["data"]["imageProduction"] = production_result(checkpoint)
        return adopted

    repair = {**production_repair(checkpoint), "round": 1, "repairIssues": issues,
              "previousUploadId": checkpoint["candidateUploadId"]}
    if design_context:
        return {**repair, "previousDirectionTurn": checkpoint["directionTurn"]}
    return {**repair, "direction": direction, "directionRunId": checkpoint["directionRunId"]}
