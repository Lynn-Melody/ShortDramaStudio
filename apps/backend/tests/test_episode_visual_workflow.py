import pytest
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from contracts.production_v1 import validate_leaf_success
from media.models import AssetVersion
from media.workflow_outputs import prepare_workflow_outputs
from production.services import create_project
from production.tasks import EpisodeAssets
from scheduler.models import Dispatch, DispatchKind, ExecutionState, Task, TaskState
from scheduler.tasks import Completed
from scheduler.worker import Worker
from studio.agent_workflows import advance_workflow
from professional_sample import DESIGN, prepare_sample
from test_global_visual_workflow import PASS, Runtime
from test_production import fake_outputs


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
UNIFORM = {"assetKey": "mei-uniform", "kind": "character", "title": "Uniform", "characterId": "mei", "description": "Navy coat"}
RAINCOAT = {"assetKey": "mei-raincoat", "kind": "character", "title": "Raincoat", "characterId": "mei", "description": "Yellow raincoat"}


def drive(runtime, until, *, images=False):
    def advance(request, inputs, checkpoint):
        if request.name == "series_story":
            return Completed(STORY)
        if request.name == "series_visual_plan":
            return Completed({"visualGuide": "warm interiors", "assets": [UNIFORM], "characterDesigns": [DESIGN]})
        if request.name == "episode_breakdown":
            first = inputs["episodeNumber"] == 1
            shot = {
                "sceneId": "station", "description": "Mei checks the station", "estimatedDurationMs": 4000,
                "assetKeys": ["mei-uniform"] if first else ["mei-uniform", "mei-raincoat"],
                "dialogue": [], "sound": [], "transition": "cut", "sourceParagraphs": [1],
            }
            return Completed({"data": {"assets": [STATION if first else RAINCOAT], "shots": [shot]}, "outputs": []})
        if request.name == "global_visual_asset" or images and request.name == "shot_image":
            return advance_workflow(request, inputs, checkpoint)
        return prepare_sample(Dispatch.objects.get(execution_id=request.execution_id, kind=DispatchKind.MANAGED))

    def prepare(execution, output):
        if execution.task.task_type.endswith("_asset") or images and execution.task.task_type == "shot_image":
            return prepare_workflow_outputs(execution, output)
        return fake_outputs(execution, output)

    for _ in range(250):
        if until():
            return
        Dispatch.objects.filter(kind=DispatchKind.MANAGED, delivered_at__isnull=True).update(
            available_at=timezone.now(),
        )
        Worker(runtime.scheduler, advance_workflow=advance, managed_prepare_outputs=prepare).tick()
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
    project, root = create_project(IDEA)
    runtime.scheduler.set_enabled(project.pk, True)

    def second_episode_progressed():
        if approved:
            return Task.objects.filter(task_type="shot_image", input__episodeNumber=2).exists()
        return Task.objects.filter(task_type="character_asset", input__episodeNumber=2,
                                   current_execution__state=ExecutionState.FAILED).exists()

    drive(runtime, second_episode_progressed)
    reviewer = root.input["positions"]["quality_reviewer"]
    assert [(agent, inputs.get("episodeNumber"), inputs["asset"]["assetKey"])
            for agent, inputs in runtime.review_inputs] == [
        (reviewer, None, "mei-uniform"), (reviewer, 1, "station"), (reviewer, 2, "mei-raincoat"),
    ]
    station = AssetVersion.objects.get(asset__asset_key="station")
    uniform = AssetVersion.objects.get(asset__asset_key="mei-uniform")
    assert station.asset.episode.number == 1 and uniform.asset.episode is None
    first_image = Task.objects.get(task_type="shot_image", input__episodeNumber=1).input
    originals = {ref["assetKey"]: ref["versionId"] for ref in first_image["assets"]}
    assert originals == {"station": str(station.pk), "mei-uniform": str(uniform.pk)}
    if approved:
        second_image = Task.objects.get(task_type="shot_image", input__episodeNumber=2).input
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
def test_native_episode_asset_batch_completes_when_no_assets_are_missing(settings, monkeypatch, tmp_path):
    runtime = Runtime(settings, monkeypatch, tmp_path)
    schedule, batch = runtime.scheduler.create_schedule(EpisodeAssets, {
        "episodeNumber": 2, "assets": [], "visualGuide": "warm interiors",
    })
    runtime.scheduler.set_enabled(schedule.pk, True)
    worker = Worker(runtime.scheduler, advance_workflow=advance_workflow)
    assert worker.tick()
    batch.refresh_from_db()
    assert batch.state == TaskState.COMPLETED and batch.output == {"versions": {}}
    assert not batch.children.exists() and not runtime.generation_calls and not runtime.review_inputs


def test_new_character_assets_must_identify_their_character():
    inputs = {"episodeNumber": 2, "script": "Mei returns.", "visualGuide": "Warm interiors.", "assets": [STATION],
              "characterDesigns": [DESIGN], "maxShotDurationMs": 5000}
    shots = [{
        "sceneId": "station", "description": "Mei returns.", "estimatedDurationMs": 1000,
        "assetKeys": [RAINCOAT["assetKey"]], "dialogue": [], "sound": [], "transition": "cut", "sourceParagraphs": [1],
    }]
    output = {"data": {"shots": shots, "assets": [dict(RAINCOAT)]}, "outputs": []}
    assert validate_leaf_success("episode_breakdown", inputs, output) == output
    del output["data"]["assets"][0]["characterId"]
    with pytest.raises(ValidationError, match="characterId"):
        validate_leaf_success("episode_breakdown", inputs, output)
