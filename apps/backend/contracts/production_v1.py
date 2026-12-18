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
DATA_ONLY_LEAVES = ( "episode_script", "episode_breakdown")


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
    transition = s.ChoiceField(choices=("cut", "continue"))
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
        return ordered_unique(characters, "name")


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
    characterDesigns = CharacterDesign(many=True)

    def validate_characterDesigns(self, designs):
        return ordered_unique(ordered_unique(designs, "characterId"), "name")

    def validate(self, data):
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
    nextEpisodeHandoff = Text(max_length=2000, allow_blank=True)


class EpisodeBreakdownInput(EpisodeInput):
    script = Text(trim_whitespace=False)
    visualGuide = Text()
    assets = AssetSpec(many=True)
    characterDesigns = CharacterDesign(many=True)
    maxShotDurationMs = Integer(min_value=1, max_value=DEFAULT_SHOT_DURATION_LIMIT_MS)


class EpisodeBreakdownData(Object):
    shots = SourcedShotSpec(many=True, allow_empty=False)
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

    def validate(self, attrs):
        if attrs["writer"] == attrs["reviewer"]:
            raise ValidationError("The prompt writer and reviewer must be different Agents.")
        return attrs


class HumanReviewNodes(Object):
    """Review nodes a project froze at creation. A missing node is off."""

    seriesStory = s.BooleanField(required=False)
    characterFront = s.BooleanField(required=False)
    aiReviewOverride = s.BooleanField(required=False)


class GlobalVisualAssetInput(VisualAssetInput):
    imageProduction = ImageProductionConfig()
    assetPromptAgents = AssetPromptAgents()
    characterDesign = CharacterDesign(required=False)
    designReferences = AssetRef(many=True, max_length=1, required=False)
    humanReview = HumanReviewNodes(required=False)


ASSET_IMAGE_VIEWS = ("front", "side", "back", "overview", "reverse", "prop")
ASSET_PROMPT_MAX_LENGTH = 2000
ASSET_PROMPT_REVIEW_V2 = "asset-prompt-review-v2"


class ArtAssetPromptView(Object):
    view = s.ChoiceField(choices=ASSET_IMAGE_VIEWS)
    prompt = Text(max_length=ASSET_PROMPT_MAX_LENGTH)
    checks = s.ListField(child=Text(max_length=240), max_length=6)
    baseView = s.ChoiceField(choices=("none", "front", "overview"))
    referenceVersionId = UUID(required=False)


class ArtAssetPromptDraft(Object):
    views = ArtAssetPromptView(many=True, allow_empty=False, max_length=3)

    def validate_views(self, views):
        return ordered_unique(views, "view")


class AssetPromptEvidence(Object):
    view = s.ChoiceField(choices=ASSET_IMAGE_VIEWS)
    quote = Text(max_length=ASSET_PROMPT_MAX_LENGTH)
    change = Text(max_length=600)


class AssetPromptReviewV2(Object):
    decision = s.ChoiceField(choices=("pass", "revise", "upstream_conflict"))
    issues = AssetPromptEvidence(many=True, max_length=6)

    def validate(self, attrs):
        failed = attrs["decision"] != "pass"
        if failed != bool(attrs["issues"]):
            raise ValidationError("Only failed reviews must include issues.")
        return attrs


class SelectedSlot(Object):
    selectedSlot = Identifier()


# One automatic rework allows two candidates of up to three views each. Every human decision on the task may
# pay for one more round (a regenerated front, or a candidate with its views), up to a cap checked at decision time.
AUTOMATIC_IMAGES, AUTOMATIC_CANDIDATES = 6, 2
IMAGES_PER_ROUND = 4
MAX_HUMAN_ROUNDS = 10
# A character may use its rounds on both the front and a blocked image review.
MAX_HUMAN_DECISIONS = 2 * MAX_HUMAN_ROUNDS
MAX_PRODUCTION_IMAGES = AUTOMATIC_IMAGES + IMAGES_PER_ROUND * MAX_HUMAN_DECISIONS
MAX_PRODUCTION_CANDIDATES = AUTOMATIC_CANDIDATES + MAX_HUMAN_DECISIONS
FORCE_ADOPT = "force_adopt"


class ImageProductionResult(Object):
    images = s.ListField(child=s.DictField(), min_length=1, max_length=MAX_PRODUCTION_IMAGES)
    candidates = s.ListField(child=s.DictField(), min_length=1, max_length=MAX_PRODUCTION_CANDIDATES)
    humanRounds = s.IntegerField(required=False, min_value=1, max_value=MAX_HUMAN_DECISIONS)

    def validate(self, attrs):
        # Records beyond one automatic rework are only valid when people sent the image back.
        human = attrs.get("humanRounds", 0)
        if (len(attrs["candidates"]) > AUTOMATIC_CANDIDATES + human
                or len(attrs["images"]) > AUTOMATIC_IMAGES + IMAGES_PER_ROUND * human):
            raise ValidationError("Image production records exceed one automatic rework.")
        return attrs


def force_adopted(candidate):
    """Whether a person adopted this candidate over a blocked image review."""
    decision = candidate.get("humanReview")
    return isinstance(decision, dict) and decision.get("decision") == FORCE_ADOPT


class ImageProductionSelectedSlot(SelectedSlot):
    imageProduction = ImageProductionResult()


class ShotImageInput(ShotInput):
    shot = ShotSpec()
    visualGuide = Text()
    assets = AssetRef(many=True)


class ShotImageSelection(Object):
    assetKey = Identifier()
    versionId = UUID()
    view = s.ChoiceField(choices=("whole", "front", "side", "back"))


class ShotDesign(Object):
    prompt = Text(max_length=10000)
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

    def validate_references(self, references):
        return ordered_unique(references, "assetKey")


class ScriptParagraph(Object):
    number = positive()
    text = Text()


class AdoptedShotDesign(ShotDesign):
    shotId = Identifier()
    scriptParagraphs = ScriptParagraph(many=True, allow_empty=False)
    sceneId = Identifier()
    characterIds = s.ListField(child=Identifier())
    estimatedDurationMs = millis(minimum=1)


class ShotImageResult(ImageProductionSelectedSlot):
    design = AdoptedShotDesign()


class ContinuationDesign(Object):
    design = AdoptedShotDesign()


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
    videoProducer = UUID()
    videoSelfCheck = s.BooleanField(required=False)
    nativeVideoModel = s.ChoiceField(choices=(NATIVE_VIDEO_MODEL,))
    visualGuide = Text()
    shotDesign = AdoptedShotDesign()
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
        design = data["shotDesign"]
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
    return shot["durationMs"] if shot["nativeAudio"]["hasDialogue"] else 0


class EditShot(Object):
    shotNumber = positive()
    video = AssetRef()
    durationMs = millis(minimum=1)
    handoff = AdoptedHandoff(required=False)
    nativeAudio = NativeAudio()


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


# Managed workflows using a data + media output envelope.
LEAVES = {
    "episode_script": ("episode_script", EpisodeScriptInput, EpisodeScriptData),
    "episode_breakdown": ("episode_breakdown", EpisodeBreakdownInput, EpisodeBreakdownData),
    "character_asset": ("global_visual_asset", VisualAssetInput, ImageProductionSelectedSlot),
    "scene_asset": ("global_visual_asset", VisualAssetInput, ImageProductionSelectedSlot),
    "prop_asset": ("global_visual_asset", VisualAssetInput, ImageProductionSelectedSlot),
    "shot_image": ("shot_image", ShotImageInput, ShotImageResult),
    "shot_video": ("native_shot_video", NativeVideoInput, VideoData),
    "episode_edit": ("native_rough_cut", EditInput, Object),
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
        if asset["kind"] == "character" and "characterId" not in asset:
            raise ValidationError({key: "New character assets must provide characterId."})
        known[key] = asset
    max_duration = inputs["maxShotDurationMs"]
    for number, shot in enumerate(data["shots"], 1):
        if shot["estimatedDurationMs"] > max_duration:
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


def validate_leaf_success(task_type, inputs, value):
    output = validated(Success, value)
    if task_type == "shot_image" and inputs["shot"]["transition"] == "continue":
        data = validated(ContinuationDesign, output["data"])
        if output["outputs"] or data["design"]["references"]:
            raise ValidationError("A continuation must wait for the actual handoff frame.")
        return {"data": data, "outputs": []}
    data = validated(LEAVES[task_type][2], output["data"])
    slots = {item["slot"]: item for item in output["outputs"]}

    if task_type in DATA_ONLY_LEAVES:
        if slots:
            raise ValidationError("This leaf only produces structured data.")
        if task_type == "episode_breakdown":
            _validate_breakdown(data, inputs)
            validate_breakdown_sources(data["shots"], inputs["script"])
    elif task_type == "episode_edit":
        if {slot: item["kind"] for slot, item in slots.items()} != DELIVERY_KINDS:
            raise ValidationError("Edit must deliver video, subtitles and timeline.")
        _validate_asset_keys(slots, {
            slot: production_asset_key(inputs["episodeNumber"], slot) for slot in DELIVERY_KINDS
        })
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
        if task_type != "shot_video":
            candidate = data["imageProduction"]["candidates"][-1]
            approved = candidate.get("review") == {"decision": "pass", "issues": []} or force_adopted(candidate)
            if candidate.get("uploadId") != slots[data["selectedSlot"]]["uploadId"] or not approved:
                raise ValidationError("Adoption requires the independently approved image upload.")
    return {**output, "data": data}
