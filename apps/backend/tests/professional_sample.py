"""Deterministic two-episode/four-shot results for managed Workflow tests only."""

from uuid import uuid4

from contracts import production_v1 as v1
from production.models import VideoSubmission
from scheduler.tasks import Completed


IDEA = "A conductor follows the last train home."
DESIGN = {
    "characterId": "mei", "name": "Mei", "ageAppearance": "Adult", "face": "Oval face",
    "hair": "Short black hair", "build": "Medium build", "wardrobe": "Grey jacket", "palette": "Cool grey and black",
    "threeView": "Neutral expression and upright stance", "expressions": ["Wary"], "poses": ["Reaching for a ticket"],
}
STORY = {
    "title": "Night Service", "world": "A night train takes a secret route.",
    "characters": [{"name": "Mei", "profile": "Conductor",
                    "voiceDescription": "A warm, adult contralto with measured, precise speech."}],
    "episodes": [{"title": f"Episode {i}", "outline": "Mei boards the train"} for i in (1, 2)],
}
VISUAL = {
    "visualGuide": "Cool fluorescent light", "characterDesigns": [DESIGN],
    "assets": [
        {"assetKey": "station", "kind": "scene", "title": "Station", "description": "An old station"},
        {"assetKey": "street", "kind": "scene", "title": "Street", "description": "A dark street"},
        {"assetKey": "mei", "kind": "character", "title": "Mei", "description": "Conductor", "characterId": "mei"},
    ],
}
SCRIPT = "INT. STATION - NIGHT\nMei: Wait!\nMei boards the train."


def descriptor(slot, key, kind):
    return {"slot": slot, "assetKey": key, "kind": kind, "title": key, "uploadId": str(uuid4())}


def fake_result(task_type, inp):
    outputs = []
    episode = inp.get("episodeNumber")
    shot = inp.get("shotNumber")

    def shot_key(role):
        return v1.production_asset_key(episode, role, shot_number=shot)

    if task_type == "series_story":
        return Completed(STORY)
    if task_type == "series_visual_plan":
        return Completed(VISUAL)
    if task_type == "character_voice":
        return Completed({"asset": {"assetKey": "production:voice:mei", "kind": "audio", "versionId": str(uuid4())}})
    if task_type == "episode_script":
        data = {"script": SCRIPT, "nextEpisodeHandoff": "Mei boards the train."}
    elif task_type == "episode_breakdown":
        data = {
            "assets": [{"assetKey": "pass", "kind": "prop", "title": "Pass", "description": "Ticket"}] if episode == 1 else [],
            "shots": [
                {"sceneId": scene, "description": "Mei climbs the stairs", "estimatedDurationMs": 4000,
                 "assetKeys": ["pass", "mei"], "transition": "cut", "sourceParagraphs": [1, 2] if i == 1 else [3],
                 "dialogue": [{"lineId": "line-1", "speaker": "Mei", "delivery": "lip_sync", "text": "Wait!"}]
                 if i == 1 else [], "sound": []}
                for i, scene in enumerate(["station", "station" if episode == 1 else "street"], 1)
            ],
        }
    elif task_type.endswith("_asset") or task_type == "shot_image":
        asset = inp.get("asset")
        key, kind = (asset["assetKey"], asset["kind"]) if asset else (shot_key("image"), "image")
        outputs = [descriptor(slot, key, kind) for slot in ("candidate", "chosen")]
        data = {"selectedSlot": "chosen", "imageProduction": {
            "images": [{"view": "frame" if shot else "overview", "uploadId": outputs[1]["uploadId"]}],
            "candidates": [{"review": {"decision": "pass", "issues": []}, "uploadId": outputs[1]["uploadId"]}],
        }}
        if shot:
            data["design"] = {
                **inp["shotDesignContext"]["identity"], "prompt": "Mei on the stairs", "references": [],
                "shotSize": "medium", "cameraAngle": "eye level", "blocking": "center", "action": "climb",
                "expression": "wary", "background": "stairs", "lightingMood": "cool", "cameraMovement": "pan",
                "videoPrompt": "Mei ascends", "continuityIn": "on stairs", "continuityOut": "on platform",
            }
    elif task_type == "shot_video":
        data = {"selectedSlot": "main", "durationMs": inp["targetDurationMs"]}
        outputs = [descriptor("main", shot_key("video"), "video")]
    elif task_type == "episode_edit":
        data = {}
        outputs = [descriptor(slot, v1.production_asset_key(episode, slot), kind)
                   for slot, kind in v1.DELIVERY_KINDS.items()]
    else:
        raise AssertionError(task_type)
    return Completed({"data": data, "outputs": outputs})


def prepare_sample(dispatch):
    execution = dispatch.execution
    outcome = fake_result(execution.task.task_type, execution.snapshot["input"])
    if execution.task.task_type == "shot_video":
        VideoSubmission.objects.get_or_create(execution=execution, step="seedance-video", defaults={"parameters": {}})
        dispatch.payload["checkpoint"] = {
            "candidate": {"slot": "main", "uploadId": outcome.output["outputs"][0]["uploadId"]},
            "check": {"decision": "pass"},
        }
        dispatch.save(update_fields=["payload"])
    return outcome
