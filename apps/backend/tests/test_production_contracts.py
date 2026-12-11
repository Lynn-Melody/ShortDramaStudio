import json
from copy import deepcopy
from pathlib import Path

import pytest
from rest_framework.exceptions import ValidationError

from contracts.production_v1 import (
    AssetRef, LEAVES, NativeVideoInput, ShotDesign, SourcedShotSpec, VERSION, validate_breakdown_sources,
    validate_leaf_input, validate_leaf_success, validated,
)
from contracts.workflow_v1 import ContinuationReadGrant, ExecutionIdentity, WorkflowCompleted, WorkflowUploadRequest


CONTRACTS_DIR = Path(__file__).resolve().parents[3] / "contracts"
SAMPLES = json.loads((CONTRACTS_DIR / "production-v1.examples.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("task_type", LEAVES)
def test_published_v1_example(task_type):
    assert SAMPLES["schemaVersion"] == VERSION
    assert SAMPLES["tasks"].keys() == LEAVES.keys()
    example = SAMPLES["tasks"][task_type]
    assert example["workflow"] == LEAVES[task_type][0]
    assert validate_leaf_input(task_type, example["input"]) == example["input"]
    assert validate_leaf_success(task_type, example["input"], example["result"]) == example["result"]


def test_published_shot_design_example_matches_registered_schema(monkeypatch):
    from importlib.util import module_from_spec, spec_from_file_location

    from jsonschema import Draft202012Validator

    workflows = CONTRACTS_DIR.parent / "workflows/n8n/t08"
    monkeypatch.syspath_prepend(str(workflows))
    spec = spec_from_file_location("n8n_media", workflows / "media.py")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    example = json.loads((CONTRACTS_DIR / "agent-v1.examples.json").read_text(encoding="utf-8"))["shotDesign"]
    result = example["result"]
    schema = module.ROLE_VERSIONS[example["role"]][example["stepVersion"]]
    Draft202012Validator(schema).validate(result["data"])
    assert validated(ShotDesign, result["data"]) == result["data"]


def test_sourced_breakdown_requires_real_paragraphs_and_dialogue():
    original = SAMPLES["tasks"]["episode_breakdown"]["result"]["data"]["shots"][0]
    quote = " ".join(line["text"] for line in original["dialogue"])
    assert quote
    source = f"Action.\n\n{quote}"
    shot = validated(SourcedShotSpec, {**original, "sourceParagraphs": [1, 2]})
    validate_breakdown_sources([shot], source)
    with pytest.raises(ValidationError, match="missing script paragraph"):
        validate_breakdown_sources([{**shot, "sourceParagraphs": [3]}], source)
    with pytest.raises(ValidationError, match="dialogue outside"):
        validate_breakdown_sources([{**shot, "sourceParagraphs": [1]}], source)


def test_sourced_breakdown_cannot_splice_dialogue_across_an_uncited_paragraph():
    original = SAMPLES["tasks"]["episode_breakdown"]["result"]["data"]["shots"][0]
    line = {**original["dialogue"][0], "text": "Don't move."}
    shot = validated(SourcedShotSpec, {**original, "sourceParagraphs": [1, 3], "dialogue": [line]})
    with pytest.raises(ValidationError, match="dialogue outside"):
        validate_breakdown_sources([shot], "Mei: Don't\nThe train rolls past.\nmove.")
    validate_breakdown_sources([{**shot, "sourceParagraphs": [1, 2]}], "Mei: Don't\nmove.")


def test_published_media_delivery_example():
    sample = json.loads((CONTRACTS_DIR / "media-v1.examples.json").read_text(encoding="utf-8"))
    assert sample["schemaVersion"] == VERSION
    example = sample["episodeEdit"]
    uploads = [validated(WorkflowUploadRequest, body) for body in example["uploadRequests"]]
    completed = validated(WorkflowCompleted, example["completion"])
    assert [body["slot"] for body in uploads] == [item["slot"] for item in completed["outputs"]]
    assert example["videoUploadGrant"]["uploadId"] == completed["outputs"][0]["uploadId"]
    case = SAMPLES["tasks"]["episode_edit"]
    assert validate_leaf_success("episode_edit", case["input"], {
        "data": completed["data"], "outputs": completed["outputs"],
    }) == case["result"]
    for output in completed["outputs"]:
        ref = validated(AssetRef, example["persistedDeliveryRefs"][output["slot"]])
        assert (ref["assetKey"], ref["kind"]) == (output["assetKey"], output["kind"])


def test_published_continuation_example():
    example = SAMPLES["continuationVideo"]
    inputs = validate_leaf_input("shot_video", example["input"])
    assert inputs == example["input"]
    assert validate_leaf_success("shot_video", inputs, example["result"]) == example["result"]
    workflow = json.loads((CONTRACTS_DIR / "workflow-v1.examples.json").read_text(encoding="utf-8"))
    grant = workflow["continuationSource"]
    assert validated(ExecutionIdentity, grant["body"]) == grant["body"]
    assert validated(ContinuationReadGrant, grant["response"])["versionId"] == inputs["continuation"]["source"]["versionId"]


def test_published_native_video_example():
    example = SAMPLES["nativeShotVideo"]
    inputs = validated(NativeVideoInput, example["input"])
    assert inputs == example["input"]
    assert validate_leaf_success("shot_video", inputs, example["result"]) == example["result"]
    edit_input = example["episodeEditInput"]
    assert validate_leaf_input("episode_edit", edit_input) == edit_input
    with pytest.raises(ValidationError, match="speaking roles in first dialogue order"):
        validated(NativeVideoInput, {**inputs, "voices": []})
    shot, = edit_input["shots"]
    mixed = {**shot, "sound": SAMPLES["tasks"]["episode_edit"]["input"]["shots"][0]["sound"]}
    with pytest.raises(ValidationError, match="cannot also have independent audio takes"):
        validate_leaf_input("episode_edit", {**edit_input, "shots": [mixed]})


def test_continuation_rejects_the_wrong_previous_video_and_cut_point():
    example = deepcopy(SAMPLES["continuationVideo"])
    inputs, result = example["input"], example["result"]
    with pytest.raises(ValidationError, match="previous shot's video"):
        validate_leaf_input("shot_video", {**inputs, "shotNumber": 3})
    result["data"]["handoff"]["outMs"] += 1
    with pytest.raises(ValidationError, match="fixed handoff image and out point"):
        validate_leaf_success("shot_video", inputs, result)
    breakdown = deepcopy(SAMPLES["tasks"]["episode_breakdown"])
    breakdown["result"]["data"]["shots"][0]["transition"] = "continue"
    with pytest.raises(ValidationError, match="first shot cannot continue"):
        validate_leaf_success("episode_breakdown", breakdown["input"], breakdown["result"])


@pytest.mark.parametrize(("task_type", "field", "value"), [
    ("episode_breakdown", "assets", [{"assetKey": "station", "kind": "scene", "title": "Station", "description": "New"}]),
    ("episode_breakdown", "shots", []),
    ("episode_script", "nextEpisodeHandoff", "x" * 2001),
    ("shot_image", "selectedSlot", "missing"),
    ("shot_dialogue", "takes", [{"lineId": "line-1", "startMs": 1, "endMs": 20, "durationMs": 1, "slot": "line-1"}]),
    ("shot_video", "durationMs", 1),
    ("shot_video", "durationMs", "1750"),
    ("episode_edit", "unexpected", True),
])
def test_invalid_result_data(task_type, field, value):
    example = deepcopy(SAMPLES["tasks"][task_type])
    example["result"]["data"][field] = value
    with pytest.raises(ValidationError):
        validate_leaf_success(task_type, example["input"], example["result"])


def test_duplicate_delivery_slot_and_wrong_kind_are_rejected():
    example = deepcopy(SAMPLES["tasks"]["episode_edit"])
    example["result"]["outputs"][1]["slot"] = "video"
    with pytest.raises(ValidationError):
        validate_leaf_success("episode_edit", example["input"], example["result"])
    example["result"]["outputs"][1]["slot"] = "subtitles"
    example["result"]["outputs"][1]["kind"] = "video"
    with pytest.raises(ValidationError):
        validate_leaf_success("episode_edit", example["input"], example["result"])


@pytest.mark.parametrize(("task_type", "wrong_key"), [
    ("shot_image", "station"),
    ("shot_image", "production:e1:s2:image"),
    ("shot_video", "production:e1:s1:image"),
    ("shot_dialogue", "production:e1:s1:sound:1"),
    ("shot_sound", "production:e1:s1:sound:2"),
    ("episode_edit", "production:e2:video"),
])
def test_derived_artifacts_reject_keys_from_other_assets(task_type, wrong_key):
    example = deepcopy(SAMPLES["tasks"][task_type])
    example["result"]["outputs"][0]["assetKey"] = wrong_key
    with pytest.raises(ValidationError, match="must match the output scope and role"):
        validate_leaf_success(task_type, example["input"], example["result"])


def test_visual_asset_cannot_use_the_reserved_production_prefix():
    inputs = deepcopy(SAMPLES["tasks"]["scene_asset"]["input"])
    inputs["asset"]["assetKey"] = "production:e1:s1:image"
    with pytest.raises(ValidationError, match="reserved for production outputs"):
        validate_leaf_input("scene_asset", inputs)


def test_shot_image_candidates_share_one_asset_key():
    example = deepcopy(SAMPLES["tasks"]["shot_image"])
    result = example["result"]
    candidate = {**result["outputs"][0], "slot": "alternate", "uploadId": "00000000-0000-4000-8000-000000000099"}
    result["outputs"].append(candidate)
    assert validate_leaf_success("shot_image", example["input"], result) == result
    candidate["assetKey"] = "production:e1:s2:image"
    with pytest.raises(ValidationError, match="must match the output scope and role"):
        validate_leaf_success("shot_image", example["input"], result)
