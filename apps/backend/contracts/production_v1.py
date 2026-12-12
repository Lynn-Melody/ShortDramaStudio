"""Production workflow wire contract v1. All times are integer milliseconds."""

from itertools import groupby

from rest_framework import serializers as s
from rest_framework.exceptions import ValidationError

from . import DEFAULT_SHOT_DURATION_LIMIT_MS


VERSION = "1"
RETRYABLE_ERROR_CODES = frozenset({"provider_busy"})
PRODUCTION_ASSET_PREFIX = "production:"
MAX_DURATION_MS = 86_400_000
MAX_NATIVE_SPEAKERS = 10
MIN_NATIVE_VIDEO_FRAME_EDGE = 300
MAX_NATIVE_VIDEO_FRAME_EDGE = 6000
MAX_IMAGE_PIXELS = 16_000_000
NATIVE_VIDEO_MODEL = "doubao-seedance-2-5-260628"
KINDS = ("character", "scene", "prop")
ART_PLAN_V2 = "series-plan-art-v2"
ART_ASSET_PROMPT_V1 = "art-asset-prompt-v1"
SOURCED_BREAKDOWN = "episode-breakdown-v4"
SHOT_DESIGN = "shot-design-v1"
DELIVERY_KINDS = {"video": "video", "subtitles": "subtitles", "timeline": "timeline"}
DATA_ONLY_LEAVES = ("series_plan", "episode_script", "episode_breakdown")


class Object(s.Serializer):
    def to_internal_value(self, data):
        if isinstance(data, dict) and (extra := data.keys() - self.fields.keys()):
            raise ValidationError({key: "Unknown field." for key in sorted(extra)})
        return super().to_internal_value(data)


class Text(s.CharField):
    def to_internal_value(self, data):
        if not isinstance(data, str):
            self.fail("invalid")
        return super().to_internal_value(data)


class Integer(s.IntegerField):
    def to_internal_value(self, data):
        if type(data) is not int:
            self.fail("invalid")
        return super().to_internal_value(data)


class Identifier(s.RegexField, Text):
    def __init__(self, **kwargs):
        super().__init__(r"\A[a-zA-Z0-9][a-zA-Z0-9_.:-]*\Z", max_length=100, **kwargs)


class UUID(s.UUIDField):
    def to_internal_value(self, data):
        if not isinstance(data, str):
            self.fail("invalid", value=data)
        return str(super().to_internal_value(data))


def positive(**kwargs):
    return Integer(min_value=1, max_value=2_147_483_647, **kwargs)


def millis(*, minimum=0, **kwargs):
    return Integer(min_value=minimum, max_value=MAX_DURATION_MS, **kwargs)


def ordered_unique(items, key):
    if len({item[key] for item in items}) != len(items):
        raise ValidationError({key: "Values must be unique."})
    return items


def production_asset_key(episode_number, role, *, shot_number=None, position=None):
    parts = [f"{PRODUCTION_ASSET_PREFIX}e{episode_number}"]
    if shot_number is not None:
        parts.append(f"s{shot_number}")
    parts.append(role)
    if position is not None:
        parts.append(str(position))
    return ":".join(parts)


class AssetSpec(Object):
    assetKey = Identifier()
    kind = s.ChoiceField(choices=KINDS)
    title = Text(max_length=200)
    description = Text()
    reverseViewPrompt = Text(required=False)
    characterId = Identifier(required=False)

    def validate_assetKey(self, key):
        if key.startswith(PRODUCTION_ASSET_PREFIX):
            raise ValidationError("This prefix is reserved for production outputs.")
        return key

    def validate(self, data):
        if "reverseViewPrompt" in data and data["kind"] != "scene":
            raise ValidationError({"reverseViewPrompt": "Only scene assets can request a reverse view."})
        if "characterId" in data and data["kind"] != "character":
            raise ValidationError({"characterId": "Only character assets can identify a character."})
        return data


class AssetRef(Object):
    assetKey = Identifier()
    kind = s.ChoiceField(choices=(*KINDS, "image", "audio", *DELIVERY_KINDS.values()))
    versionId = UUID()


class Output(Object):
    slot = Identifier()
    assetKey = Identifier()
    kind = s.ChoiceField(choices=(*KINDS, "image", "audio", *DELIVERY_KINDS.values()))
    title = Text(max_length=200)
    uploadId = UUID()


class EpisodeOutline(Object):
    title = Text(max_length=200)
    outline = Text()


class Line(Object):
    lineId = Identifier()
    speaker = Text(max_length=200)
    text = Text()
    delivery = s.ChoiceField(choices=("lip_sync", "voiceover", "in_world"))


class Sound(Object):
    cueId = Identifier()
    description = Text()


class ShotSpec(Object):
    sceneId = Identifier()
    description = Text()
    estimatedDurationMs = millis(minimum=1)
    assetKeys = s.ListField(child=Identifier())
    dialogue = Line(many=True)
    sound = Sound(many=True)
    transition = s.ChoiceField(choices=("cut", "continue"), required=False)
    sourceOutMs = millis(minimum=1, required=False)

    def validate(self, data):
        if "sourceOutMs" in data and data.get("transition") != "continue":
            raise ValidationError({"sourceOutMs": "Only a continuation can set the previous video's out point."})
        return data

    def validate_assetKeys(self, keys):
        if len(set(keys)) != len(keys):
            raise ValidationError("Asset keys must be unique.")
        return keys

    def validate_dialogue(self, lines):
        return ordered_unique(lines, "lineId")

    def validate_sound(self, cues):
        return ordered_unique(cues, "cueId")


class SourcedShotSpec(ShotSpec):
    sourceParagraphs = s.ListField(child=positive(), allow_empty=False)

    def validate_sourceParagraphs(self, paragraphs):
        if sorted(set(paragraphs)) != paragraphs:
            raise ValidationError("Script paragraph numbers must be unique and increasing.")
        return paragraphs


def script_paragraphs(script):
    """Number nonblank lines in the adopted screenplay from one."""
    return list(enumerate((line.strip() for line in script.splitlines() if line.strip()), 1))


class EpisodeInput(Object):
    episodeNumber = positive()


class ShotInput(EpisodeInput):
    shotNumber = positive()


class SeriesPlanInput(Object):
    idea = Text()


class CharacterProfile(Object):
    name = Text(max_length=200)
    profile = Text()
    voiceDescription = Text(min_length=20, max_length=1000, required=False)


class SeriesStoryData(Object):
    title = Text(max_length=200)
    world = Text()
    characters = CharacterProfile(many=True, required=False)
    episodes = EpisodeOutline(many=True, allow_empty=False)

    def validate_characters(self, characters):
        return ordered_unique(characters, "name") if any("voiceDescription" in role for role in characters) else characters


class CharacterDesign(Object):
    characterId = Identifier()
    name = Text(max_length=200)
    ageAppearance = Text()
    face = Text()
    hair = Text()
    build = Text()
    wardrobe = Text()
    palette = Text()
    threeView = Text()
    expressions = s.ListField(child=Text(), allow_empty=False)
    poses = s.ListField(child=Text(), allow_empty=False)


class SeriesVisualPlanData(Object):
    visualGuide = Text()
    assets = AssetSpec(many=True)
    characterDesigns = CharacterDesign(many=True, required=False)

    def validate_characterDesigns(self, designs):
        return ordered_unique(ordered_unique(designs, "characterId"), "name")

    def validate(self, data):
        if "characterDesigns" in data:
            ids = {design["characterId"] for design in data["characterDesigns"]}
            if any(asset.get("characterId") not in ids for asset in data["assets"] if asset["kind"] == "character"):
                raise ValidationError({"assets": "Character assets must identify a character from the visual plan."})
        return data

    def validate_assets(self, assets):
        return ordered_unique(assets, "assetKey")


class SeriesPlanData(SeriesStoryData, SeriesVisualPlanData):
    pass


class EpisodeScriptInput(EpisodeInput):
    seriesTitle = Text(max_length=200)
    world = Text()
    visualGuide = Text()
    episode = EpisodeOutline()
    characters = CharacterProfile(many=True, required=False)
    assets = AssetSpec(many=True)
    previousEpisodeHandoff = Text(max_length=2000, required=False)


class EpisodeScriptData(Object):
    script = Text(trim_whitespace=False)
    nextEpisodeHandoff = Text(max_length=2000, allow_blank=True, required=False)


class EpisodeBreakdownInput(EpisodeInput):
    script = Text(trim_whitespace=False)
    visualGuide = Text()
    assets = AssetSpec(many=True)
    characterDesigns = CharacterDesign(many=True, required=False)
    maxShotDurationMs = Integer(min_value=1, max_value=DEFAULT_SHOT_DURATION_LIMIT_MS, required=False)


class EpisodeBreakdownData(Object):
    shots = ShotSpec(many=True, allow_empty=False)
    assets = AssetSpec(many=True)

    def validate_assets(self, assets):
        return ordered_unique(assets, "assetKey")


class VisualAssetInput(Object):
    episodeNumber = positive(required=False)
    asset = AssetSpec()
    visualGuide = Text()


def valid_native_video_frame_size(width, height):
    short, long = sorted((width, height))
    return MIN_NATIVE_VIDEO_FRAME_EDGE <= short and long <= MAX_NATIVE_VIDEO_FRAME_EDGE and 5 * short >= 2 * long


class ImageResolution(Object):
    width = Integer(min_value=MIN_NATIVE_VIDEO_FRAME_EDGE, max_value=MAX_NATIVE_VIDEO_FRAME_EDGE)
    height = Integer(min_value=MIN_NATIVE_VIDEO_FRAME_EDGE, max_value=MAX_NATIVE_VIDEO_FRAME_EDGE)

    def validate(self, attrs):
        width, height = attrs["width"], attrs["height"]
        if not valid_native_video_frame_size(width, height):
            raise ValidationError("Frame aspect ratio must be between 0.4 and 2.5 for native video.")
        if width * height > MAX_IMAGE_PIXELS:
            raise ValidationError(f"Image resolution exceeds {MAX_IMAGE_PIXELS} pixels.")
        return attrs


class ImageProductionConfig(Object):
    agent = UUID()
    frameSize = ImageResolution(required=False)


class AssetPromptAgents(Object):
    writer = UUID()
    reviewer = UUID()
    writerVersion = s.ChoiceField(choices=(ART_ASSET_PROMPT_V1,), required=False)

    def validate(self, attrs):
        if attrs["writer"] == attrs["reviewer"]:
            raise ValidationError("The prompt writer and reviewer must be different Agents.")
        return attrs


class GlobalVisualAssetInput(VisualAssetInput):
    imageReviewer = UUID()
    imageProduction = ImageProductionConfig(required=False)
    assetPromptAgents = AssetPromptAgents(required=False)
    characterDesign = CharacterDesign(required=False)
    designReferences = AssetRef(many=True, max_length=1, required=False)


ASSET_IMAGE_VIEWS = ("front", "side", "back", "overview", "reverse", "prop")
ASSET_PROMPT_MAX_LENGTH = 2000
ASSET_PROMPT_REVIEW_V1 = "asset-prompt-review-v1"
ASSET_PROMPT_REVIEW_V2 = "asset-prompt-review-v2"


class AssetPromptView(Object):
    view = s.ChoiceField(choices=ASSET_IMAGE_VIEWS)
    prompt = Text(max_length=ASSET_PROMPT_MAX_LENGTH)
    checks = s.ListField(child=Text(max_length=240), min_length=1, max_length=6)


class AssetPromptDraft(Object):
    views = AssetPromptView(many=True, allow_empty=False, max_length=3)

    def validate_views(self, views):
        return ordered_unique(views, "view")


class ArtAssetPromptView(AssetPromptView):
    checks = s.ListField(child=Text(max_length=240), max_length=6)
    baseView = s.ChoiceField(choices=("none", "front", "overview"))
    referenceVersionId = UUID(required=False)


class ArtAssetPromptDraft(AssetPromptDraft):
    views = ArtAssetPromptView(many=True, allow_empty=False, max_length=3)


class AssetPromptReview(Object):
    decision = s.ChoiceField(choices=("pass", "revise", "upstream_conflict"))
    issues = s.ListField(child=Text(max_length=600), max_length=6)

    def validate(self, attrs):
        failed = attrs["decision"] != "pass"
        if failed != bool(attrs["issues"]):
            raise ValidationError("Only failed reviews must include issues.")
        return attrs


class AssetPromptEvidence(Object):
    view = s.ChoiceField(choices=ASSET_IMAGE_VIEWS)
    quote = Text(max_length=ASSET_PROMPT_MAX_LENGTH)
    change = Text(max_length=600)


class AssetPromptReviewV2(AssetPromptReview):
    issues = AssetPromptEvidence(many=True, max_length=6)


class SelectedSlot(Object):
    selectedSlot = Identifier()


class ImageProductionResult(Object):
    images = s.ListField(child=s.DictField(), min_length=1, max_length=6)
    candidates = s.ListField(child=s.DictField(), min_length=1, max_length=2)


class ImageProductionSelectedSlot(SelectedSlot):
    imageProduction = ImageProductionResult()


class ShotImageInput(ShotInput):
    shot = ShotSpec()
    visualGuide = Text()
    assets = AssetRef(many=True)


class SourcedEpisodeBreakdownData(EpisodeBreakdownData):
    shots = SourcedShotSpec(many=True, allow_empty=False)


class ShotImageSelection(Object):
    assetKey = Identifier()
    versionId = UUID()
    view = s.ChoiceField(choices=("whole", "front", "side", "back"))


class ShotImageDirection(Object):
    prompt = Text(max_length=10000)
    references = ShotImageSelection(many=True, max_length=100)

    def validate_references(self, references):
        return ordered_unique(references, "assetKey")


class ShotDesign(ShotImageDirection):
    references = ShotImageSelection(many=True, max_length=9)
    shotSize = Text(max_length=200)
    cameraAngle = Text(max_length=300)
    blocking = Text(max_length=1000)
    action = Text(max_length=1000)
    expression = Text(max_length=1000)
    background = Text(max_length=1000)
    lightingMood = Text(max_length=1000)
    cameraMovement = Text(max_length=1000)
    videoPrompt = Text(max_length=10000)
    continuityIn = Text(max_length=1000)
    continuityOut = Text(max_length=1000)


class ScriptParagraph(Object):
    number = positive()
    text = Text()


class AdoptedShotDesign(ShotDesign):
    shotId = Identifier()
    scriptParagraphs = ScriptParagraph(many=True, allow_empty=False)
    sceneId = Identifier()
    characterIds = s.ListField(child=Identifier())
    estimatedDurationMs = millis(minimum=1)


class DialogueTaskInput(ShotInput):
    dialogue = Line(many=True)


class DialogueInput(DialogueTaskInput):
    dialogue = Line(many=True, allow_empty=False)


class DialogueTiming(Object):
    lineId = Identifier()
    startMs = millis()
    endMs = millis(minimum=1)
    durationMs = millis(minimum=1)

    def validate(self, attrs):
        if attrs["endMs"] - attrs["startMs"] != attrs["durationMs"]:
            raise ValidationError("endMs minus startMs must equal durationMs.")
        return attrs


class DialogueTake(DialogueTiming):
    slot = Identifier()


class DialogueData(Object):
    takes = DialogueTake(many=True, allow_empty=False)


class AdoptedDialogue(DialogueTiming):
    delivery = s.ChoiceField(choices=("lip_sync", "voiceover", "in_world"))
    text = Text()
    audio = AssetRef()


class ContinuationInput(Object):
    source = AssetRef()
    durationMs = millis(minimum=1)
    outMs = millis(minimum=1)

    def validate(self, data):
        if data["source"]["kind"] != "video" or data["outMs"] > data["durationMs"]:
            raise ValidationError("The continuation out point must fall within its source video.")
        return data


class VideoInput(ShotInput):
    sceneId = Identifier()
    description = Text()
    firstFrame = AssetRef(allow_null=True)
    lastFrame = AssetRef(allow_null=True)
    lipSync = AdoptedDialogue(many=True)
    targetDurationMs = millis(minimum=1)
    continuation = ContinuationInput(required=False)

    def validate(self, data):
        if continuation := data.get("continuation"):
            if (data["shotNumber"] == 1 or data["firstFrame"] is not None
                    or continuation["source"]["assetKey"] != production_asset_key(
                        data["episodeNumber"], "video", shot_number=data["shotNumber"] - 1,
                    )):
                raise ValidationError({"continuation": "Use the previous shot's video to derive the first frame."})
        elif data["firstFrame"] is None:
            raise ValidationError({"firstFrame": "A cut requires a first frame."})
        return data


class SpeakerVoice(Object):
    speaker = Text(max_length=200)
    asset = AssetRef()

    def validate_asset(self, ref):
        if ref["kind"] != "audio":
            raise ValidationError("A speaker voice requires an audio version.")
        return ref


class NativeVideoInput(VideoInput):
    videoProducer = UUID(required=False)
    lipSync = None
    nativeVideoModel = s.ChoiceField(choices=(NATIVE_VIDEO_MODEL,))
    visualGuide = Text()
    shotDesign = AdoptedShotDesign(required=False)
    voices = SpeakerVoice(many=True, max_length=MAX_NATIVE_SPEAKERS)
    dialogue = Line(many=True)
    sound = Sound(many=True)

    def validate(self, data):
        data = super().validate(data)
        speakers = list(dict.fromkeys(line["speaker"] for line in data["dialogue"]))
        voices = data["voices"]
        if speakers != [voice["speaker"] for voice in voices]:
            raise ValidationError("Voice references must cover the speaking roles in first dialogue order.")
        if len({voice["asset"]["versionId"] for voice in voices}) != len(voices):
            raise ValidationError("Each speaking role requires its own voice reference.")
        if data.get("videoProducer") and not data.get("shotDesign"):
            raise ValidationError("Professional video production requires an adopted shot design.")
        if design := data.get("shotDesign"):
            shot_id = production_asset_key(data["episodeNumber"], "design", shot_number=data["shotNumber"])
            if (design["shotId"], design["sceneId"], design["estimatedDurationMs"]) != (
                shot_id, data["sceneId"], data["targetDurationMs"],
            ):
                raise ValidationError({"shotDesign": "Design identity must match the fixed video scope."})
        return data


class ContinuationTiming(Object):
    frameMs = millis()
    outMs = millis(minimum=1)

    def validate(self, data):
        if data["frameMs"] >= data["outMs"]:
            raise ValidationError("The handoff frame must precede the out point.")
        return data


class VideoData(SelectedSlot):
    durationMs = millis(minimum=1)
    handoff = ContinuationTiming(required=False)


class SoundInput(ShotInput):
    sound = Sound(many=True)
    targetDurationMs = millis(minimum=1)


class SoundTake(Object):
    cueId = Identifier()
    slot = Identifier()


class SoundData(Object):
    takes = SoundTake(many=True)


class AdoptedSound(Object):
    cueId = Identifier()
    audio = AssetRef()


class AdoptedHandoff(ContinuationTiming):
    source = AssetRef()
    frame = AssetRef()

    def validate(self, data):
        data = super().validate(data)
        if (data["source"]["kind"], data["frame"]["kind"]) != ("video", "image"):
            raise ValidationError("A handoff requires the source video and the derived image.")
        return data


class NativeAudio(Object):
    hasDialogue = s.BooleanField()


def minimum_handoff_out(shot):
    if shot.get("nativeAudio", {}).get("hasDialogue"):
        return shot["durationMs"]
    return max((line["endMs"] for line in shot["dialogue"]), default=0)


class EditShot(Object):
    shotNumber = positive()
    video = AssetRef()
    durationMs = millis(minimum=1)
    dialogue = AdoptedDialogue(many=True)
    sound = AdoptedSound(many=True)
    handoff = AdoptedHandoff(required=False)
    nativeAudio = NativeAudio(required=False)

    def validate(self, data):
        if "nativeAudio" in data and (data["dialogue"] or data["sound"]):
            raise ValidationError("A native soundtrack cannot also have independent audio takes.")
        return data


class EditInput(EpisodeInput):
    title = Text(max_length=200)
    shots = EditShot(many=True, allow_empty=False)

    def validate_shots(self, shots):
        for index, shot in enumerate(shots):
            if handoff := shot.get("handoff"):
                if not index:
                    raise ValidationError("A first shot cannot continue a previous video.")
                previous = shots[index - 1]
                minimum_out = minimum_handoff_out(previous)
                if (previous["shotNumber"] + 1 != shot["shotNumber"] or handoff["source"] != previous["video"]
                        or not minimum_out <= handoff["outMs"] <= previous["durationMs"]):
                    raise ValidationError("A handoff must use the preceding adopted video and preserve its dialogue.")
        return shots


# The result envelope binds to taskType and schemaVersion in the HTTP layer.
# Here the scheduler handles success or failure and supplies the task identity.
LEAVES = {
    "series_plan": ("series_plan", SeriesPlanInput, SeriesPlanData),
    "episode_script": ("episode_script", EpisodeScriptInput, EpisodeScriptData),
    "episode_breakdown": ("episode_breakdown", EpisodeBreakdownInput, EpisodeBreakdownData),
    "character_asset": ("visual_asset", VisualAssetInput, SelectedSlot),
    "scene_asset": ("visual_asset", VisualAssetInput, SelectedSlot),
    "prop_asset": ("visual_asset", VisualAssetInput, SelectedSlot),
    "shot_image": ("shot_image", ShotImageInput, SelectedSlot),
    "shot_dialogue": ("shot_audio", DialogueInput, DialogueData),
    "shot_video": ("shot_video", VideoInput, VideoData),
    "shot_sound": ("shot_audio", SoundInput, SoundData),
    "episode_edit": ("episode_edit", EditInput, Object),
}


def validated(serializer_class, data, **kwargs):
    serializer = serializer_class(data=data, **kwargs)
    serializer.is_valid(raise_exception=True)
    return serializer.validated_data


class Success(Object):
    data = s.DictField()
    outputs = Output(many=True)

    def validate_outputs(self, outputs):
        ordered_unique(outputs, "uploadId")
        return ordered_unique(outputs, "slot")


def validate_leaf_input(task_type, value):
    data = validated(LEAVES[task_type][1], value)
    if task_type.endswith("_asset") and data["asset"]["kind"] != task_type.removesuffix("_asset"):
        raise ValidationError("Asset kind must match task type.")
    return data


def _validate_breakdown(data, inputs):
    if data["shots"][0].get("transition") == "continue":
        raise ValidationError({"shots": "A first shot cannot continue a previous shot."})
    known = {asset["assetKey"]: asset for asset in inputs["assets"]}
    for asset in data["assets"]:
        key = asset["assetKey"]
        if key in known:
            raise ValidationError({key: "Existing assets must be referenced by key only."})
        if "characterDesigns" in inputs and asset["kind"] == "character" and "characterId" not in asset:
            raise ValidationError({key: "New character assets must provide characterId."})
        known[key] = asset
    max_duration = inputs.get("maxShotDurationMs")
    for number, shot in enumerate(data["shots"], 1):
        if max_duration is not None and shot["estimatedDurationMs"] > max_duration:
            raise ValidationError({"shots": f"Shot {number} exceeds the estimated duration limit of {max_duration} ms."})
        scene = known.get(shot["sceneId"])
        if scene is None or scene["kind"] != "scene":
            raise ValidationError("sceneId must identify a declared scene asset.")
        if set(shot["assetKeys"]) - known.keys():
            raise ValidationError("Each shot asset key must identify a declared asset.")


def validate_breakdown_sources(shots, script):
    paragraphs = dict(script_paragraphs(script))
    for number, shot in enumerate(shots, 1):
        citations = shot["sourceParagraphs"]
        if any(index not in paragraphs for index in citations):
            raise ValidationError({"shots": f"Shot {number} refers to a missing script paragraph."})
        # Adjacent source numbers share an offset from their position in the citation list.
        source_blocks = []
        for _, contiguous in groupby(enumerate(citations), key=lambda item: item[1] - item[0]):
            block = " ".join(paragraphs[index] for _, index in contiguous)
            source_blocks.append(" ".join(block.split()))
        for line in shot["dialogue"]:
            text = " ".join(line["text"].split())
            if not any(text in block for block in source_blocks):
                raise ValidationError({"shots": f"Shot {number} has dialogue outside its cited script text."})


def _validate_asset_keys(slots, expected):
    if {slot: item["assetKey"] for slot, item in slots.items()} != expected:
        raise ValidationError({"outputs": "Asset keys must match the output scope and role."})


def _validate_takes(data, inputs, slots, *, input_key, id_key):
    takes = data["takes"]
    if [take[id_key] for take in takes] != [item[id_key] for item in inputs[input_key]]:
        raise ValidationError("Takes must cover the input IDs in input order.")
    if len(takes) != len(slots) or {take["slot"] for take in takes} != slots.keys():
        raise ValidationError("Every take must use a distinct declared output slot.")
    if any(output["kind"] != "audio" for output in slots.values()):
        raise ValidationError("All takes require audio outputs.")
    _validate_asset_keys(slots, {
        take["slot"]: production_asset_key(
            inputs["episodeNumber"], input_key, shot_number=inputs["shotNumber"], position=position,
        )
        for position, take in enumerate(takes, 1)
    })
    if input_key == "dialogue":
        if any(left["endMs"] > right["startMs"] for left, right in zip(takes, takes[1:])):
            raise ValidationError("Dialogue takes must be chronological and non-overlapping.")


def validate_leaf_success(task_type, inputs, value, *, data_serializer=None):
    output = validated(Success, value)
    data = validated(data_serializer or LEAVES[task_type][2], output["data"])
    slots = {item["slot"]: item for item in output["outputs"]}

    if task_type in DATA_ONLY_LEAVES:
        if slots:
            raise ValidationError("This leaf only produces structured data.")
        if task_type == "episode_breakdown":
            _validate_breakdown(data, inputs)
    elif task_type == "episode_edit":
        if {slot: item["kind"] for slot, item in slots.items()} != DELIVERY_KINDS:
            raise ValidationError("Edit must deliver video, subtitles and timeline.")
        _validate_asset_keys(slots, {
            slot: production_asset_key(inputs["episodeNumber"], slot) for slot in DELIVERY_KINDS
        })
    elif task_type == "shot_dialogue":
        _validate_takes(data, inputs, slots, input_key="dialogue", id_key="lineId")
    elif task_type == "shot_sound":
        _validate_takes(data, inputs, slots, input_key="sound", id_key="cueId")
    else:
        if task_type == "shot_video":
            if data["durationMs"] < inputs["targetDurationMs"]:
                raise ValidationError("The selected video must cover the requested duration.")
            continuation = inputs.get("continuation")
            if bool(continuation) != ("handoff" in data):
                raise ValidationError("Only continuation video requires a handoff frame.")
            if continuation:
                shot_number = inputs["shotNumber"]
                if (set(slots) != {"handoff", data["selectedSlot"]} or data["selectedSlot"] == "handoff"
                        or slots["handoff"]["kind"] != "image" or data["handoff"]["outMs"] != continuation["outMs"]
                        or slots["handoff"]["assetKey"] != production_asset_key(
                            inputs["episodeNumber"], "handoff", shot_number=shot_number,
                        )):
                    raise ValidationError("The continuation must return its fixed handoff image and out point.")
                del slots["handoff"]
        asset = inputs.get("asset")
        kind = asset["kind"] if asset else {"shot_image": "image", "shot_video": "video"}[task_type]
        if data["selectedSlot"] not in slots or any(item["kind"] != kind for item in slots.values()):
            raise ValidationError("Candidates must match the output kind and include the selected slot.")
        key = asset["assetKey"] if asset else production_asset_key(
            inputs["episodeNumber"], kind, shot_number=inputs["shotNumber"],
        )
        _validate_asset_keys(slots, dict.fromkeys(slots, key))
    return {**output, "data": data}
