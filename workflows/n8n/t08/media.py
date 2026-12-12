"""Media workflow graphs and Agent output schemas for tool instructions."""

from graph import DEADLINE, EXECUTION, IDENTITY, PLATFORM_URL, Graph, first, item
from series_plan import TEXT, data, items, prompt, record

PRODUCTION_NAME = {
    "visual_asset": ("关键视觉素材", "imageProducer", "image_producer", "asset-image-v1"),
    "shot_image": ("分镜图", "imageProducer", "image_producer", "shot-image-v1"),
    "shot_audio": ("分镜音频", "soundDirector", "sound_director", "shot-audio-v1"),
    "shot_video": ("分镜视频", "videoProducer", "video_producer", "shot-video-v1"),
    "episode_edit": ("分集剪辑联调", "editor", "postproduction_editor", "edit-fixture-v1"),
}
DIRECTED = {
    "shot_image": ("shot-composition-v1", "描述分镜首帧的构图、站位、动作起点和视觉焦点。"),
    "shot_video": ("shot-performance-v1", "沿用首尾帧，描述目标时长内的动作、表演和镜头节奏。"),
}
BRIEF = record(instructions=TEXT)
ASSET_VIEWS = ["front", "side", "back", "overview", "reverse", "prop"]
ASSET_PROMPT_TEXT = {**TEXT, "maxLength": 2000}
ASSET_PROMPT_CHECKS = {**items({**TEXT, "maxLength": 240}, 1), "maxItems": 6}
ASSET_PROMPT = record(views={**items(record(
    view={"enum": ASSET_VIEWS},
    prompt=ASSET_PROMPT_TEXT,
    checks=ASSET_PROMPT_CHECKS,
), 1), "maxItems": 3})
ART_ASSET_PROMPT_VIEW = record(
    view={"enum": ASSET_VIEWS}, prompt=ASSET_PROMPT_TEXT, checks={**ASSET_PROMPT_CHECKS, "minItems": 0},
    baseView={"enum": ["none", "front", "overview"]},
)
ART_ASSET_PROMPT_VIEW["properties"]["referenceVersionId"] = {"type": "string", "format": "uuid"}
ART_ASSET_PROMPT = record(views={**items(ART_ASSET_PROMPT_VIEW, 1), "maxItems": 3})
ASSET_PROMPT_REVIEW = {"type": "object", "oneOf": [
    record(decision={"const": "pass"}, issues={"const": []}),
    record(decision={"enum": ["revise", "upstream_conflict"]},
           issues={**items({**TEXT, "maxLength": 600}, 1), "maxItems": 6}),
]}
ASSET_PROMPT_REVIEW_EVIDENCE = record(
    view={"enum": ASSET_VIEWS}, quote=ASSET_PROMPT_TEXT, change={**TEXT, "maxLength": 600},
)
ASSET_PROMPT_REVIEW_V2 = {"type": "object", "oneOf": [
    record(decision={"const": "pass"}, issues={"const": []}),
    record(decision={"enum": ["revise", "upstream_conflict"]},
           issues={**items(ASSET_PROMPT_REVIEW_EVIDENCE, 1), "maxItems": 6}),
]}
SHOT_COMPOSITION = record(
    prompt={**TEXT, "maxLength": 10000},
    references={**items(record(assetKey=TEXT, versionId={"type": "string", "format": "uuid"},
                               view={"enum": ["whole", "front", "side", "back"]})), "maxItems": 100},
)


SHOT_DESIGN = record(
    **{**SHOT_COMPOSITION["properties"], "references": {**SHOT_COMPOSITION["properties"]["references"], "maxItems": 9}},
    shotSize={**TEXT, "maxLength": 200}, cameraAngle={**TEXT, "maxLength": 300},
    **{key: {**TEXT, "maxLength": 1000} for key in (
        "blocking", "action", "expression", "background", "lightingMood", "cameraMovement",
        "continuityIn", "continuityOut",
    )},
    videoPrompt={**TEXT, "maxLength": 10000},
)


def image_review(views, *, cited=False):
    fields = {"criterion": {**TEXT, "maxLength": 240}} if cited else {}
    issue = record(
        view={"enum": views}, **fields, location={**TEXT, "maxLength": 250}, evidence={**TEXT, "maxLength": 600},
        acceptance={**TEXT, "maxLength": 600},
    )
    return {"type": "object", "oneOf": [
        record(decision={"const": "pass"}, issues={"const": []}),
        record(decision={"const": "revise"}, issues={**items(issue, 1), "maxItems": 8}),
        record(decision={"const": "manual"}, issues={**items(issue, 1), "maxItems": 8}),
    ]}


ROLE_VERSIONS = {
    **{role: {version: BRIEF for _, _, candidate, version in PRODUCTION_NAME.values() if candidate == role}
       for role in sorted({item[2] for item in PRODUCTION_NAME.values()})},
    "storyboard_director": {
        **{version: BRIEF for version, _ in DIRECTED.values()},
        "shot-composition-v2": SHOT_COMPOSITION,
        "shot-design-v1": SHOT_DESIGN,
    },
    "art_director": {"art-asset-prompt-v1": ART_ASSET_PROMPT},
    "image_prompt_reviewer": {
        "asset-prompt-review-v1": ASSET_PROMPT_REVIEW,
        "asset-prompt-review-v2": ASSET_PROMPT_REVIEW_V2,
    },
    "image_reviewer": {
        "global-image-review-v1": image_review(["front", "side", "back", "overview", "reverse", "prop", "all"]),
        # Each issue cites the approved check it fails, or a defect the platform lists in the prompt.
        "global-image-review-v2": image_review(["front", "side", "back", "overview", "reverse", "prop", "all"], cited=True),
        "shot-image-review-v1": image_review(["frame", "all"]),
    },
}
ROLE_VERSIONS["image_producer"].update({
    "asset-prompt-v1": ASSET_PROMPT,
    "image-production-check-v1": record(
        outcome={"enum": ["consistent", "issues", "uncertain"]},
        findings={**items({**TEXT, "maxLength": 400}), "maxItems": 5},
    ),
})
VIDEO_NOTE = {**TEXT, "maxLength": 1200}
VIDEO_BLOCK = record(
    decision={"const": "block"}, owner={"enum": ["image_producer", "storyboard_director", "director",
                                                 "sound_director", "manual"]}, evidence=VIDEO_NOTE,
)
ROLE_VERSIONS["video_producer"].update({
    "video-production-plan-v1": {"type": "object", "oneOf": [
        record(decision={"const": "produce"}, instructions=VIDEO_NOTE), VIDEO_BLOCK,
    ]},
    "video-production-check-v1": {"type": "object", "oneOf": [
        record(decision={"const": "pass"}),
        record(decision={"const": "repair"}, evidence=VIDEO_NOTE, instructions=VIDEO_NOTE), VIDEO_BLOCK,
    ]},
})
INSTRUCTIONS = {
    "visual_asset": "按固定素材及全剧视觉规范提供一张关键参考图的生图指令。",
    "shot_image": "根据构图与平台固定的参考图版本提供一张分镜首帧的生图指令。",
    "shot_video": "结合表演说明、平台固定的首尾帧、对口型音频和目标时长提供图生视频指令。"
                  "有 continuation 时从上一镜实际交接帧接拍，延续接缝处动作和道具位置。",
    "shot_audio": "为平台固定输入中每条对白或音效给出可执行的声音制作指令，保留原 ID 与次序。",
    "episode_edit": "以平台固定的镜头顺序和声音版本提出剪辑和混音说明，供合成交付联调。",
}

# Keep asset identity and slot choices in the workflow. The media tool reports actual file sizes and timings.
CONTINUATION_OUTPUT = r"""
    if (input.continuation) {
      const { handoff } = $('Generate media').first().json;
      if (!handoff || handoff.outMs !== input.continuation.outMs || !Number.isInteger(handoff.frameMs)
          || handoff.frameMs < 0 || handoff.frameMs >= handoff.outMs) {
        throw new Error('Media tool did not report the fixed continuation out point.');
      }
      outputs.push(output('handoff', shotKey + ':handoff', 'image'));
      data.handoff = { frameMs: handoff.frameMs, outMs: handoff.outMs };
    }"""
COMPOSE_OUTPUT = r"""
const input = $('Accept').first().json.input;
const { taskType } = $('Dispatch').first().json.body;
const { files } = $('Generate media').first().json;
const episodeKey = 'production:e' + input.episodeNumber;
const shotKey = episodeKey + ':s' + input.shotNumber;
const maximumDuration = 86400000;
let data = {};
let outputs = [];
function output(slot, assetKey, kind) {
  return { slot, assetKey, kind, title: assetKey };
}
switch (taskType) {
  case 'character_asset':
  case 'scene_asset':
  case 'prop_asset':
    outputs = [output('main', input.asset.assetKey, input.asset.kind)];
    data = { selectedSlot: 'main' };
    break;
  case 'shot_image':
    outputs = [output('main', shotKey + ':image', 'image')];
    data = { selectedSlot: 'main' };
    break;
  case 'shot_video': {
    const durationMs = files[0]?.durationMs;
    if (!Number.isInteger(durationMs) || durationMs < input.targetDurationMs || durationMs > maximumDuration) {
      throw new Error('Video duration does not cover the shot target.');
    }
    outputs = [output('main', shotKey + ':video', 'video')];
    data = { selectedSlot: 'main', durationMs };/* handoff */
    break;
  }
  case 'shot_sound':
    outputs = input.sound.map((cue, index) => output('sound-' + (index + 1), shotKey + ':sound:' + (index + 1), 'audio'));
    data = { takes: input.sound.map((cue, index) => ({ cueId: cue.cueId, slot: outputs[index].slot })) };
    break;
  case 'shot_dialogue': {
    let nextStart = 0;
    outputs = input.dialogue.map((line, index) => output('line-' + (index + 1), shotKey + ':dialogue:' + (index + 1), 'audio'));
    data = { takes: input.dialogue.map((line, index) => {
      const slot = outputs[index].slot;
      const durationMs = files.find(file => file.slot === slot)?.durationMs;
      if (!Number.isInteger(durationMs) || durationMs < 1 || nextStart + durationMs + 250 > maximumDuration) {
        throw new Error('Invalid measured dialogue duration.');
      }
      const startMs = nextStart;
      const endMs = startMs + durationMs;
      nextStart = endMs + 100;
      return { lineId: line.lineId, slot, startMs, durationMs, endMs };
    }) };
    break;
  }
  case 'episode_edit':
    outputs = ['video', 'subtitles', 'timeline'].map(slot => output(slot, episodeKey + ':' + slot, slot));
    break;
  default:
    throw new Error('Unexpected media task type.');
}
if (outputs.length !== files.length) throw new Error('Media output count mismatch.');
const contentPatterns = {
  character: /^image\//, scene: /^image\//, prop: /^image\//, image: /^image\//,
  audio: /^audio\//, video: /^video\//, subtitles: /^text\/vtt$/, timeline: /^application\/json$/,
};
const uploads = outputs.map(({ slot, kind }) => {
  const file = files.find(candidate => candidate.slot === slot);
  if (!file || !Number.isSafeInteger(file.sizeBytes) || file.sizeBytes < 1 || file.sizeBytes > 5 * 1024 ** 3
      || typeof file.contentType !== 'string' || !contentPatterns[kind].test(file.contentType)) {
    throw new Error('Invalid file manifest for slot ' + slot);
  }
  return { slot, sizeBytes: file.sizeBytes, contentType: file.contentType };
});
return [{ json: { data, outputs, uploads } }];
"""

ASSET_REFS = {
    "shot_image": "$('Accept').first().json.input.assets",
    "shot_video": r"""(() => {
      const input = $('Accept').first().json.input;
      const refs = [input.firstFrame, input.lastFrame, ...input.lipSync.map(line => line.audio)].filter(Boolean);
      return [...new Map(refs.map(ref => [ref.versionId, ref])).values()];
    })()""",
}


def build(workflow, agent_ids=None):
    title, slot, role, version = PRODUCTION_NAME[workflow]
    graph = Graph(workflow, f"T08 {title}")
    slots = {slot: ""}
    if workflow in DIRECTED:
        slots["storyboardDirector"] = ""
    entry = graph.dispatch(agent_ids or slots)
    prev, branch = entry, 0
    if workflow == "shot_audio":
        empty = graph.check("无需音效", "$('Dispatch').first().json.body.taskType === 'shot_sound'"
                            " && $('Accept').first().json.input.sound.length === 0", (880, 0))
        graph.connect(entry, empty)
        graph.complete(empty, "回传空音效", "{ takes: [] }", (1100, 220))
        prev, branch = empty, 1
    refs = ASSET_REFS.get(workflow, "[]")
    if workflow in DIRECTED:
        direction_version, instruction = DIRECTED[workflow]
        prev = graph.agent(prev, name="分镜导演", role="storyboard_director", version=direction_version,
                           key=f"{workflow}.direction", agent="storyboardDirector",
                           prompt=prompt(instruction), x=1100, y=0, refs=refs, branch=branch)
        instruction = prompt(INSTRUCTIONS[workflow], direction=data(prev))
        x = 2640
    else:
        instruction, x = prompt(INSTRUCTIONS[workflow]), 1100
    planned = graph.agent(prev, name=title + "方案", role=role, version=version, key=f"{workflow}.plan",
                          agent=slot, prompt=instruction, refs=refs, x=x, y=0, branch=branch)
    media_tool(graph, planned, x + 1540)
    return graph.export()


def media_tool(graph, planned, x):
    status = graph.status("Check before media generation", (x, 0))
    eligibility = graph.code("Check media eligibility", "\n".join([
        f"if ($input.first().json.active !== true || !(Date.now() < Date.parse({DEADLINE}))) return [];",
        "return $input.all();",
    ]), (x + 220, 0)) if graph.workflow == "shot_video" else None
    fixed = f"{first('Accept')}.input"
    source_read = f", ...({fixed}.continuation ? {{ sourceRead: $input.first().json }} : {{}})" if eligibility else ""
    guard = [f"if ($input.first().json.active !== true || !(Date.now() < Date.parse({DEADLINE}))) return [];"]
    prepare = graph.code("Prepare media request", "\n".join([
        *(guard if eligibility is None else []),
        IDENTITY,
        item(f"{{ ...{EXECUTION}, taskType: {first('Dispatch')}.body.taskType, deadlineAt: {DEADLINE}, "
             f"input: {first('Accept')}.input, plan: {data(planned)}{source_read} }}"),
    ]), (x + 220, 0))
    base = "http://t08-media:8021"
    generate = graph.http("Generate media", "media", "POST", base + "/generate", (x + 440, 0),
                          body="$json", timeout=120000, idempotency="$json.executionId")
    register_input = graph.code("Prepare media registration", "\n".join([
        IDENTITY,
        "const { jobId } = $input.first().json;",
        "if (typeof jobId !== 'string' || !jobId.trim() || jobId.length > 200) throw new Error('Missing media job ID.');",
        item(f"{{ ...{EXECUTION}, provider: 't08-media-tool', jobId }}"),
    ]), (x + 660, 0))
    register = graph.http("Register media job", "platform", "PUT", f"={PLATFORM_URL}/provider-jobs/media",
                          (x + 880, 0), body="$json")
    manifest_code = COMPOSE_OUTPUT.replace("/* handoff */", CONTINUATION_OUTPUT if eligibility else "")
    if eligibility:
        manifest_code = manifest_code.replace("files[0]", "files.find(file => file.slot === 'main')")
    manifest = graph.code("Validate media manifest", manifest_code.strip(), (x + 1100, 0))
    requests = graph.code("Prepare upload grants", "\n".join([
        IDENTITY,
        "return $input.first().json.uploads.map(upload => ({ json: { ..."+EXECUTION+", ...upload } }));",
    ]), (x + 1320, 0))
    authorize = graph.http("Authorize uploads", "platform", "POST", f"={PLATFORM_URL}/uploads",
                           (x + 1540, 0), body="$json")
    grants = graph.code("Collect signed grants", "\n".join([
        f"const uploads = {first(manifest)}.uploads;",
        f"const jobId = {first(generate)}.jobId;",
        "const grants = $input.all().map((entry, index) => ({ slot: uploads[index].slot, ...entry.json }));",
        item("{ jobId, grants }"),
    ]), (x + 1760, 0))
    transfer = graph.http("Write private media", "media", "POST", base + "/upload", (x + 1980, 0),
                          body="$json", timeout=120000)
    complete = graph.code("Submit media result", "\n".join([
        IDENTITY,
        f"const {{ data, outputs }} = {first(manifest)};",
        f"const {{ grants }} = {first(grants)};",
        "const uploadIds = new Map(grants.map(grant => [grant.slot, grant.uploadId]));",
        item(f"{{ ...{EXECUTION}, outcome: 'completed', data, "
             "outputs: outputs.map(output => ({ ...output, uploadId: uploadIds.get(output.slot) })) }"),
    ]), (x + 2200, 0))
    graph.connect(planned, status)
    if eligibility:
        continuation = graph.check("Read source for continuation", f"!!{first('Accept')}.input.continuation", (x + 220, -220))
        sign = graph.http("Authorize continuation source", "platform", "POST", f"={PLATFORM_URL}/continuation-source",
                          (x + 440, -220), body=f"(({EXECUTION}) => ({EXECUTION}))({first('Dispatch')}.body)")
        graph.chain(status, eligibility, continuation, sign, prepare)
        graph.connect(continuation, prepare, 1)
    else:
        graph.connect(status, prepare)
    graph.chain(prepare, generate, register_input, register, manifest, requests, authorize,
                grants, transfer, complete, graph.result)
    next(node for node in graph.nodes if node["name"] == graph.result)["position"] = [x + 2420, 220]
