from importlib import import_module
from pathlib import Path
from uuid import uuid4

import pytest
from django.utils import timezone
from jsonschema import Draft202012Validator
from rest_framework.exceptions import ValidationError

from contracts.production_v1 import validate_leaf_success
from media.models import AssetVersion
from media.workflow_outputs import prepare_workflow_outputs
from production.models import Project
from production.series_plan_tasks import ShortDramaV2
from production.services import create_project
from production.tasks import EpisodeAssets
from scheduler.models import Dispatch, DispatchKind, ExecutionState, Task, TaskState
from scheduler.tasks import Completed
from scheduler.worker import Worker
from studio.agent_workflows import advance_workflow
from test_global_visual_workflow import PASS, Runtime
from test_production import Pipeline


IDEA = "A conductor returns to the same station in a different coat."
STORY = {
    "title": "Night Service", "world": "The station is closed.",
    "characters": [{"name": "Mei", "profile": "Conductor"}],
    "episodes": [{"title": f"Episode {number}", "outline": "Mei checks the station."} for number in (1, 2)],
}
STATION = {
    "assetKey": "station", "kind": "scene", "title": "Station",
    "description": "Entrance on the south side, ticket booth to the east.",
    "reverseViewPrompt": "Show the employee door behind the ticket booth.",
}
UNIFORM = {"assetKey": "mei-uniform", "kind": "character", "title": "Uniform", "description": "Navy coat"}
RAINCOAT = {"assetKey": "mei-raincoat", "kind": "character", "title": "Raincoat", "description": "Yellow raincoat"}


def configure(settings):
    settings.SERIES_PLAN_AGENTS = {role: str(uuid4()) for role in ("writer", "reviewer", "artDirector")}
    settings.EPISODE_SCRIPT_AGENTS = {}
    settings.EPISODE_BREAKDOWN_AGENTS = {}
    settings.GLOBAL_IMAGE_REVIEWER = str(uuid4())
    return settings.GLOBAL_IMAGE_REVIEWER


def drive(runtime, pipeline, until, *, include_continuation=False, visual_plan=None, raincoat=RAINCOAT):
    def advance(request, inputs, checkpoint):
        if request.name == "series_story":
            return Completed(STORY)
        if request.name == "series_visual_plan":
            return Completed(visual_plan or {"visualGuide": "warm interiors", "assets": [UNIFORM]})
        return advance_workflow(request, inputs, checkpoint)

    for _ in range(250):
        if until():
            return
        for request, inputs in list(pipeline.pending.values()):
            result = None
            if request.task_type == "episode_breakdown":
                first = inputs["episodeNumber"] == 1
                shots = [{
                    "sceneId": "station", "description": "Mei checks the station", "estimatedDurationMs": 800,
                    "assetKeys": ["mei-uniform"] if first else ["mei-uniform", "mei-raincoat"],
                    "dialogue": [], "sound": [], "transition": "cut",
                }]
                if first and include_continuation:
                    shots.append({**shots[0], "transition": "continue"})
                result = Completed({"data": {
                    "assets": [STATION if first else raincoat],
                    "shots": shots,
                }, "outputs": []})
            pipeline.complete(request, inputs, result=result)
        Dispatch.objects.filter(kind=DispatchKind.MANAGED, delivered_at__isnull=True).update(
            available_at=timezone.now(),
        )
        Worker(runtime.scheduler, dispatch_workflow=pipeline.accept, advance_workflow=advance,
               managed_prepare_outputs=prepare_workflow_outputs).tick()
    pytest.fail("The episode asset workflow did not reach the expected state")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("approved", [True, False])
def test_episode_assets_reuse_adopted_versions_and_wait_for_new_costume_review(
    approved, settings, monkeypatch, tmp_path,
):
    runtime = Runtime(settings, monkeypatch, tmp_path)
    runtime.fail_first_generation = False
    final_review = PASS if approved else {"decision": "manual", "issues": [{
        "view": "front", "location": "Coat", "evidence": "Colour is unclear", "acceptance": "Show the yellow coat",
    }]}
    runtime.programmed_reviews[:] = [PASS, PASS, final_review]
    pipeline = Pipeline()
    reviewer = configure(settings)
    project, root = create_project(IDEA)
    runtime.scheduler.set_enabled(project.pk, True)

    def second_episode_progressed():
        if approved:
            return any(inputs["episodeNumber"] == 2 for _, inputs in pipeline.requests("shot_image"))
        return Task.objects.filter(task_type="character_asset", input__episodeNumber=2,
                                   current_execution__state=ExecutionState.FAILED).exists()

    drive(runtime, pipeline, second_episode_progressed)
    assert root.input["imageReviewer"] == root.input["episodeAssetReviewer"] == reviewer
    assert [(inputs.get("episodeNumber"), inputs["asset"]["assetKey"]) for inputs in runtime.generation_inputs] == [
        (None, "mei-uniform"), (None, "mei-uniform"), (None, "mei-uniform"),
        (1, "station"), (1, "station"),
        (2, "mei-raincoat"), (2, "mei-raincoat"), (2, "mei-raincoat"),
    ]
    assert [(agent, inputs.get("episodeNumber"), inputs["asset"]["assetKey"])
            for agent, inputs in runtime.review_inputs] == [
        (reviewer, None, "mei-uniform"), (reviewer, 1, "station"), (reviewer, 2, "mei-raincoat"),
    ]
    station = AssetVersion.objects.get(asset__asset_key="station")
    uniform = AssetVersion.objects.get(asset__asset_key="mei-uniform")
    assert station.asset.episode.number == 1 and uniform.asset.episode is None
    first_image, = [inputs for request, inputs in pipeline.calls if request.task_type == "shot_image"
                    and inputs["episodeNumber"] == 1]
    originals = {ref["assetKey"]: ref["versionId"] for ref in first_image["assets"]}
    assert originals == {"station": str(station.pk), "mei-uniform": str(uniform.pk)}
    if approved:
        (_, second_image), = pipeline.requests("shot_image")
        raincoat = AssetVersion.objects.get(asset__asset_key="mei-raincoat")
        assert raincoat.asset.episode.number == 2
        assert str(raincoat.upload_id) == runtime.audits[-1][0]
        assert {ref["assetKey"]: ref["versionId"] for ref in second_image["assets"]} == {
            **originals, "mei-raincoat": str(raincoat.pk),
        }
    else:
        assert not AssetVersion.objects.filter(asset__asset_key="mei-raincoat").exists()
        assert not Task.objects.filter(task_type="shot_image", input__episodeNumber=2).exists()


@pytest.mark.django_db(transaction=True)
def test_existing_global_only_project_keeps_legacy_episode_assets(settings, monkeypatch, tmp_path):
    runtime = Runtime(settings, monkeypatch, tmp_path)
    runtime.fail_first_generation = False
    runtime.programmed_reviews[:] = [PASS]
    pipeline = Pipeline()
    configure(settings)
    previous_reviewer = str(uuid4())
    schedule, old_root = runtime.scheduler.create_schedule(ShortDramaV2, {
        "idea": IDEA, "agentBindings": settings.SERIES_PLAN_AGENTS, "imageReviewer": previous_reviewer,
    })
    project = Project.objects.create(schedule=schedule, idea=IDEA)
    assert create_project(IDEA, project_id=project.pk) == (project, old_root)
    runtime.scheduler.set_enabled(project.pk, True)
    drive(runtime, pipeline, lambda: bool(pipeline.requests("scene_asset")))

    (request, inputs), = pipeline.requests("scene_asset")
    assert inputs["episodeNumber"] == 1 and inputs["asset"] == STATION
    assert Dispatch.objects.filter(execution_id=request.execution_id, kind=DispatchKind.WORKFLOW).exists()
    assert [agent for agent, _ in runtime.review_inputs] == [previous_reviewer]
    assert all("episodeNumber" not in inputs for inputs in runtime.generation_inputs)
    assert "episodeAssetReviewer" not in old_root.input


@pytest.mark.django_db(transaction=True)
def test_native_episode_asset_batch_completes_when_no_assets_are_missing(settings, monkeypatch, tmp_path):
    runtime = Runtime(settings, monkeypatch, tmp_path)
    schedule, batch = runtime.scheduler.create_schedule(EpisodeAssets, {
        "episodeNumber": 2, "assets": [], "visualGuide": "warm interiors", "imageReviewer": str(uuid4()),
    })
    runtime.scheduler.set_enabled(schedule.pk, True)
    worker = Worker(runtime.scheduler, advance_workflow=advance_workflow)
    assert worker.tick()
    batch.refresh_from_db()
    assert batch.state == TaskState.COMPLETED and batch.output == {"versions": {}}
    assert not batch.children.exists() and not runtime.generation_calls and not runtime.review_inputs


def test_director_v2_allows_reverse_view_prompt_for_scene_assets_only(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "workflows/n8n/t08"))
    director_contracts = import_module("episodes").ROLE_VERSIONS["director"]
    legacy, current = (Draft202012Validator(director_contracts[version]["properties"]["assets"]["items"])
                       for version in ("episode-breakdown-v1", "episode-breakdown-v2"))
    assert not legacy.is_valid(STATION)
    assert current.is_valid(STATION) and current.is_valid(UNIFORM)
    assert not current.is_valid({**RAINCOAT, "reverseViewPrompt": STATION["reverseViewPrompt"]})


def test_director_v3_requires_new_character_assets_to_identify_their_character(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "workflows/n8n/t08"))
    director = import_module("episodes").ROLE_VERSIONS["director"]
    schema = Draft202012Validator(director["episode-breakdown-v3"])
    inputs = {"episodeNumber": 2, "script": "Mei returns.", "visualGuide": "Warm interiors.", "assets": [STATION]}
    shots = [{
        "sceneId": "station", "description": "Mei returns.", "estimatedDurationMs": 1000,
        "assetKeys": [RAINCOAT["assetKey"]], "dialogue": [], "sound": [], "transition": "cut",
    }]
    data = {"shots": shots, "assets": [RAINCOAT]}
    output = {"data": data, "outputs": []}
    assert Draft202012Validator(director["episode-breakdown-v2"]).is_valid(data)
    assert validate_leaf_success("episode_breakdown", inputs, output) == output
    current = {**inputs, "characterDesigns": []}
    assert not schema.is_valid(data)
    with pytest.raises(ValidationError, match="characterId"):
        validate_leaf_success("episode_breakdown", current, output)

    identified = {**data, "assets": [{**RAINCOAT, "characterId": "mei"}]}
    schema.validate(identified)
    assert validate_leaf_success("episode_breakdown", current, {**output, "data": identified})["data"] == identified
