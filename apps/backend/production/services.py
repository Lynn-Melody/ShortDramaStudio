import json
from uuid import UUID, uuid4

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from rest_framework.exceptions import ValidationError

from contracts import production_v1 as v1
from scheduler.models import Task
from scheduler.worker import configured_scheduler

from .models import Project
from .series_plan_tasks import ShortDramaV2
from .tasks import ShortDrama


@transaction.atomic
def create_project(idea, *, project_id=None, definition_version=None, scheduler=None):
    """Create a paused project and its root, or return the original rows on replay."""
    inputs = v1.validate_leaf_input("series_plan", {"idea": idea})
    existing = None
    if project_id is None:
        project_id = uuid4()
    else:
        project_id = UUID(str(project_id))
        existing = Task.objects.filter(schedule_id=project_id, parent__isnull=True).first()
    if definition_version is None:
        if existing is not None:
            definition_version = existing.definition_version
        else:
            definition_version = ShortDramaV2.definition_version if settings.SERIES_PLAN_AGENTS else ShortDrama.definition_version
    if definition_version == ShortDramaV2.definition_version:
        bindings = existing.input.get("agentBindings") if existing is not None else settings.SERIES_PLAN_AGENTS
        if not bindings:
            if existing is not None:
                # Let the scheduler reject reusing an existing ID for a different definition.
                bindings = {}
            else:
                raise ImproperlyConfigured("Native series planning requires STUDIO_SERIES_PLAN_AGENTS")
        inputs["agentBindings"] = bindings
        art_plan_version = existing.input.get("artPlanVersion") if existing is not None else v1.ART_PLAN_V2
        if art_plan_version:
            inputs["artPlanVersion"] = art_plan_version
        voice_enabled = existing.input.get("characterVoices") if existing is not None else settings.CHARACTER_VOICES
        if voice_enabled:
            inputs["characterVoices"] = True
        reviewer = existing.input.get("imageReviewer") if existing is not None else settings.GLOBAL_IMAGE_REVIEWER
        if reviewer:
            inputs["imageReviewer"] = reviewer
            episode_reviewer = existing.input.get("episodeAssetReviewer") if existing is not None else reviewer
            if episode_reviewer:
                inputs["episodeAssetReviewer"] = episode_reviewer
            shot_image = existing.input.get("shotImageAgents") if existing is not None else (
                {**settings.SHOT_IMAGE_AGENTS, "reviewer": reviewer} if settings.SHOT_IMAGE_AGENTS else None
            )
            if shot_image:
                inputs["shotImageAgents"] = ({**shot_image, "readReferences": True} if existing is None else shot_image)
    asset_prompt_agents = existing.input.get("assetPromptAgents") if existing is not None else settings.ASSET_PROMPT_AGENTS
    if asset_prompt_agents:
        if not inputs.get("imageReviewer"):
            raise ImproperlyConfigured("Asset prompt review requires native planning and image review")
        if existing is None:
            director = inputs["agentBindings"]["artDirector"]
            reviewer = asset_prompt_agents["reviewer"]
            if director in (reviewer, inputs["imageReviewer"]):
                raise ImproperlyConfigured("The art director must be distinct from the prompt and image reviewers")
            asset_prompt_agents = {"writer": director, "reviewer": reviewer, "writerVersion": v1.ART_ASSET_PROMPT_V1}
        inputs["assetPromptAgents"] = v1.validated(v1.AssetPromptAgents, asset_prompt_agents)
    model = existing.input.get("nativeVideoModel") if existing is not None else settings.NATIVE_VIDEO_MODEL
    if model:
        if existing is None:
            if model != v1.NATIVE_VIDEO_MODEL:
                raise ImproperlyConfigured(f"STUDIO_NATIVE_VIDEO_MODEL must be {v1.NATIVE_VIDEO_MODEL}")
            if not inputs.get("characterVoices"):
                raise ImproperlyConfigured("Native shot video requires native series planning and STUDIO_CHARACTER_VOICES=1")
        inputs["nativeVideoModel"] = model
        if existing is None or existing.input.get("nativeRoughCut"):
            inputs["nativeRoughCut"] = True
    script_agents = existing.input.get("episodeScriptAgents") if existing is not None else settings.EPISODE_SCRIPT_AGENTS
    if script_agents:
        inputs["episodeScriptAgents"] = script_agents
    if existing is not None:
        breakdown = existing.input.get("episodeBreakdown")
    elif settings.EPISODE_BREAKDOWN_AGENTS:
        breakdown = {
            "agents": settings.EPISODE_BREAKDOWN_AGENTS,
            "maxShotDurationMs": settings.EPISODE_MAX_SHOT_DURATION_MS,
            "sessionByEpisode": True,
        }
    else:
        breakdown = None
    if breakdown:
        inputs["episodeBreakdown"] = breakdown
    if existing is None and breakdown and model and (shot_agents := inputs.get("shotImageAgents")):
        if shot_agents["director"] == shot_agents["reviewer"]:
            raise ImproperlyConfigured("The storyboard director must be distinct from the image reviewer")
        inputs["shotImageAgents"] = {**shot_agents, "designVersion": v1.SHOT_DESIGN}
    if existing is not None:
        if "imageProduction" in existing.input:
            inputs["imageProduction"] = existing.input["imageProduction"]
    elif settings.IMAGE_PRODUCTION:
        inputs["imageProduction"] = _image_production_config(inputs)
    if existing is not None:
        if "videoProducer" in existing.input:
            inputs["videoProducer"] = existing.input["videoProducer"]
    elif settings.VIDEO_PRODUCTION:
        producer = settings.VIDEO_PRODUCTION["producer"]
        storyboard = inputs.get("shotImageAgents", {})
        if storyboard.get("designVersion") != v1.SHOT_DESIGN:
            raise ImproperlyConfigured("Video production requires native storyboard design and native video")
        if producer in (storyboard["director"], storyboard["reviewer"], inputs.get("imageProduction", {}).get("agent")):
            raise ImproperlyConfigured("Use a distinct video producer")
        inputs["videoProducer"] = producer
    scheduler = scheduler if scheduler is not None else configured_scheduler()
    root_class = scheduler.registry.resolve(ShortDrama.task_type, definition_version)
    schedule, root = scheduler.create_schedule(root_class, inputs, schedule_id=project_id)
    project, _ = Project.objects.get_or_create(schedule=schedule, defaults={"idea": inputs["idea"]})
    return project, root


def _image_production_config(inputs):
    try:
        config = v1.validated(v1.ImageProductionConfig, json.loads(settings.IMAGE_PRODUCTION))
    except (ValueError, ValidationError) as exc:
        raise ImproperlyConfigured("STUDIO_IMAGE_PRODUCTION requires an Agent UUID and optional frameSize") from exc
    storyboard = inputs.get("shotImageAgents", {})
    art = inputs.get("assetPromptAgents", {})
    if storyboard.get("designVersion") != v1.SHOT_DESIGN or art.get("writerVersion") != v1.ART_ASSET_PROMPT_V1:
        raise ImproperlyConfigured("Image production requires native storyboard and art prompt approval")
    if config["agent"] in (storyboard["director"], storyboard["reviewer"], art["writer"], art["reviewer"]):
        raise ImproperlyConfigured("Image production requires an Agent distinct from image direction and review")
    return config
