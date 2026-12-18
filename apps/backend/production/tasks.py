from contracts.production_v1 import (
    MAX_NATIVE_SPEAKERS, NATIVE_VIDEO_MODEL, minimum_handoff_out, production_asset_key, script_paragraphs,
)
from scheduler.tasks import PlanError

from . import leaves
from .series_plan_tasks import ProductionTask, SeriesPlan


def _positions(inputs, *roles):
    return {role: inputs["positions"][role] for role in roles}


def _image_production(inputs):
    policy = {"agent": inputs["positions"]["image_producer"]}
    if "frameSize" in inputs:
        policy["frameSize"] = inputs["frameSize"]
    return policy


def _human_review(inputs, *nodes):
    """Pass on the frozen review nodes a stage uses. Nothing is added while they are all off."""
    frozen = inputs.get("humanReview") or {}
    flags = {node: bool(frozen.get(node)) for node in nodes}
    return {"humanReview": flags} if any(flags.values()) else {}


def _asset_settings(inputs):
    return {
        "assetPromptAgents": {
            "writer": inputs["positions"]["art_director"],
            "reviewer": inputs["positions"]["quality_reviewer"],
        },
        "imageProduction": _image_production(inputs),
        **_human_review(inputs, "characterFront", "aiReviewOverride"),
    }


class ShortDrama(ProductionTask):
    task_type = "short_drama"
    definition_version = "3"
    stages = ("plan", "global_assets", "episodes")

    def on_init(self):
        self.child_keys = self.stages
        self.child_total = len(self.child_keys)

    def on_processing(self):
        if self.cur_step == 0:
            return self.wait_for_stage("plan", SeriesPlan, {
                "idea": self.input["idea"],
                "positions": _positions(self.input, "screenwriter", "script_reviewer", "art_director"),
                **_human_review(self.input, "seriesStory"),
            })
        plan = self.child_output("plan")
        if self.cur_step == 1:
            return self.wait_for_stage("global_assets", GlobalAssets, {
                **_asset_settings(self.input), "assets": plan["assets"], "visualGuide": plan["visualGuide"],
                "characterDesigns": plan["characterDesigns"],
                "voices": [
                    {"title": role["name"], "description": role["voiceDescription"]}
                    for role in plan.get("characters", ()) if "voiceDescription" in role
                ],
            })
        if self.cur_step == 2:
            assets = self.child_output("global_assets")
            return self.wait_for_stage("episodes", AllEpisodes, {
                **{key: value for key, value in self.input.items() if key != "idea"},
                "plan": plan, "versions": assets["versions"], "voices": assets.get("voices", {}),
            })
        return self.finish({"title": plan["title"], "episodes": self.child_output("episodes")["episodes"]})


class AssetBatch(ProductionTask):
    def voice_keys(self):
        return ()

    def on_init(self):
        self.child_keys = (*[asset["assetKey"] for asset in self.input["assets"]], *self.voice_keys())
        self.child_total = len(self.child_keys)

    def on_processing(self):
        if not self.child_keys:
            return self.finish({"versions": {}}, reason="No missing visual assets")
        if self.cur_step == 0:
            context = {key: value for key, value in self.input.items()
                       if key not in ("assets", "voices", "characterDesigns", "characterReferences")}
            designs = {design["characterId"]: design for design in self.input.get("characterDesigns", ())}
            references = self.input.get("characterReferences", {})
            children = []
            for asset in self.input["assets"]:
                inputs = {**context, "asset": asset}
                character_id = asset.get("characterId")
                if character_id in designs:
                    inputs["characterDesign"] = designs[character_id]
                if character_id in references:
                    inputs["designReferences"] = [references[character_id]]
                children.append(self.child(asset["assetKey"], leaves.VISUAL_ASSETS[asset["kind"]], inputs))
            children.extend(
                self.child(key, leaves.CharacterVoice, {"asset": voice})
                for key, voice in zip(self.voice_keys(), self.input.get("voices", ()), strict=True)
            )
            return self.wait_for_children(children, self.child_keys, next_step=1)
        versions = {asset["assetKey"]: self.child_output(asset["assetKey"])["asset"] for asset in self.input["assets"]}
        output = {"versions": versions}
        if voice_keys := self.voice_keys():
            output["voices"] = {
                voice["title"]: self.child_output(key)["asset"]
                for key, voice in zip(voice_keys, self.input["voices"], strict=True)
            }
        return self.finish(output)


class GlobalAssets(AssetBatch):
    task_type = "global_assets"

    def voice_keys(self):
        return tuple(f"production:voice:{n}" for n in range(len(self.input.get("voices", ()))))


class EpisodeAssets(AssetBatch):
    task_type = "episode_assets"


class AllEpisodes(ProductionTask):
    task_type = "all_episodes"

    def on_init(self):
        self.child_total = len(self.input["plan"]["episodes"])
        self.child_keys = tuple(str(n) for n in range(1, self.child_total + 1))

    def on_processing(self):
        plan = self.input["plan"]
        index = self.cur_step
        if index == len(plan["episodes"]):
            return self.finish({"episodes": [self.child_output(str(n))["delivery"] for n in range(1, index + 1)]})

        if index == 0:
            assets, versions = plan["assets"], self.input["versions"]
            handoff = None
        else:
            previous = self.child_output(str(index))
            assets, versions = previous["assets"], previous["versions"]
            handoff = previous.get("nextEpisodeHandoff")
        episode_input = {
            "episodeNumber": index + 1,
            "episode": plan["episodes"][index],
            "seriesTitle": plan["title"],
            "visualGuide": plan["visualGuide"],
            "world": plan["world"],
            "characters": plan.get("characters", []),
            "assets": assets,
            "versions": versions,
        }
        episode_input["characterDesigns"] = plan["characterDesigns"]
        if handoff:
            episode_input["previousEpisodeHandoff"] = handoff
        for key in ("voices", "positions", "maxShotDurationMs", "frameSize", "videoSelfCheck", "humanReview"):
            if key in self.input:
                episode_input[key] = self.input[key]
        return self.wait_for_stage(str(index + 1), MakeEpisode, episode_input)


class MakeEpisode(ProductionTask):
    task_type = "make_episode"
    stages = ("script", "breakdown", "assets", "images", "shots", "edit")

    def on_init(self):
        self.child_keys = self.stages
        self.child_total = len(self.child_keys)

    def on_processing(self):
        scope = {"episodeNumber": self.input["episodeNumber"]}
        guide = self.input["visualGuide"]
        if self.cur_step == 0:
            script_input = {
                **scope, "seriesTitle": self.input["seriesTitle"], "world": self.input["world"],
                "episode": self.input["episode"], "visualGuide": guide, "assets": self.input["assets"],
                "characters": self.input["characters"],
            }
            if handoff := self.input.get("previousEpisodeHandoff"):
                script_input["previousEpisodeHandoff"] = handoff
            script_input["positions"] = _positions(self.input, "screenwriter", "script_reviewer")
            return self.wait_for_stage("script", leaves.EpisodeScript, script_input)
        if self.cur_step == 1:
            breakdown_input = {
                **scope, "script": self.child_output("script")["script"], "visualGuide": guide,
                "assets": self.input["assets"],
            }
            breakdown_input.update(
                positions=_positions(self.input, "director"),
                maxShotDurationMs=self.input["maxShotDurationMs"],
                characterDesigns=self.input["characterDesigns"],
                nativeSpeakers=list(self.input["voices"]),
            )
            return self.wait_for_stage("breakdown", leaves.EpisodeBreakdown, breakdown_input)
        breakdown = self.child_output("breakdown")
        if self.cur_step == 2:
            references = {}
            for asset in self.input["assets"]:
                if character_id := asset.get("characterId"):
                    references.setdefault(character_id, self.input["versions"][asset["assetKey"]])
            return self.wait_for_stage("assets", EpisodeAssets, {
                **scope, **_asset_settings(self.input), "assets": breakdown["assets"], "visualGuide": guide,
                "characterDesigns": self.input["characterDesigns"], "characterReferences": references,
            })
        versions = {**self.input["versions"], **self.child_output("assets")["versions"]}
        if self.cur_step == 3:
            return self.wait_for_stage("images", AllShotImages, {
                **scope, "shots": breakdown["shots"], "visualGuide": guide, "versions": versions,
                "shotImageAgents": _positions(self.input, "storyboard_director", "quality_reviewer"),
                "imageProduction": _image_production(self.input),
                **_human_review(self.input, "aiReviewOverride"),
                "scriptParagraphs": [
                    {"number": number, "text": text}
                    for number, text in script_paragraphs(self.child_output("script")["script"])
                ],
                "assetSpecs": {
                    asset["assetKey"]: asset for asset in (*self.input["assets"], *breakdown["assets"])
                },
            })
        if self.cur_step == 4:
            return self.wait_for_stage("shots", AllShots, {
                **scope, "shots": breakdown["shots"], "images": self.child_output("images")["shots"],
                "voices": self.input["voices"], "visualGuide": guide,
                "videoProducer": self.input["positions"]["video_producer"],
                "videoSelfCheck": self.input.get("videoSelfCheck", True),
            })
        if self.cur_step == 5:
            return self.wait_for_stage("edit", leaves.EpisodeEdit, {
                **scope, "title": self.input["episode"]["title"], "shots": self.child_output("shots")["shots"],
            })
        output = {
            "assets": [*self.input["assets"], *breakdown["assets"]], "versions": versions,
            "delivery": {**scope, **self.child_output("edit")},
        }
        if handoff := self.child_output("script").get("nextEpisodeHandoff"):
            output["nextEpisodeHandoff"] = handoff
        return self.finish(output)


class ShotBatch(ProductionTask):
    def on_init(self):
        self.child_total = len(self.input["shots"])
        self.child_keys = tuple(str(n) for n in range(1, self.child_total + 1))

    def on_processing(self):
        if not self.input["shots"]:
            return self.finish({"shots": []}, reason="No shots in batch")
        if self.cur_step == 0:
            children = [
                self.shot_child(n, shot)
                for n, shot in enumerate(self.input["shots"], 1)
            ]
            return self.wait_for_children(children, [child.key for child in children], next_step=1)
        return self.finish({"shots": [
            self.shot_result(n) for n in range(1, len(self.input["shots"]) + 1)
        ]})

    def shot_result(self, number):
        return self.child_output(str(number))

    def shot_scope(self, number):
        return {"episodeNumber": self.input["episodeNumber"], "shotNumber": number}

    def shot_child(self, number, shot):
        return self.child(str(number), self.leaf_task, self.shot_input(number, shot))


class AllShotImages(ShotBatch):
    task_type = "all_shot_images"
    leaf_task = leaves.ShotImage

    def shot_result(self, number):
        result = super().shot_result(number)
        return {key: result[key] for key in ("image", "design") if key in result}

    def shot_input(self, number, shot):
        keys = dict.fromkeys([shot["sceneId"], *shot["assetKeys"]])
        return {
            **self.shot_scope(number),
            "shot": {key: value for key, value in shot.items() if key != "sourceParagraphs"},
            "visualGuide": self.input["visualGuide"],
            "assets": [self.input["versions"][key] for key in keys],
            "shotImageAgents": self.input["shotImageAgents"],
            "shotDesignContext": self.design_context(number, shot, keys),
            "imageProduction": self.input["imageProduction"],
            **({"humanReview": self.input["humanReview"]} if "humanReview" in self.input else {}),
        }

    def design_context(self, number, shot, keys):
        assets = [self.input["assetSpecs"][key] for key in keys]
        selected = set(shot["sourceParagraphs"])
        episode = self.input["episodeNumber"]
        shots = self.input["shots"]
        return {
            "identity": {
                "shotId": production_asset_key(episode, "design", shot_number=number),
                "scriptParagraphs": [part for part in self.input["scriptParagraphs"] if part["number"] in selected],
                "sceneId": shot["sceneId"], "estimatedDurationMs": shot["estimatedDurationMs"],
                "characterIds": list(dict.fromkeys(
                    asset["characterId"] for asset in assets if "characterId" in asset
                )),
            },
            "assetSpecs": assets,
            "previousShot": shots[number - 2] if number > 1 else None,
            "nextShot": shots[number] if number < len(shots) else None,
        }


class MakeShot(ProductionTask):
    task_type = "make_shot"

    def on_init(self):
        self.child_keys = ("video",)
        self.child_total = 1

    def _native_video(self, shot, scope, continuation):
        if self.cur_step:
            video = dict(self.child_output("video"))
            video.pop("videoProduction", None)
            return self.finish({"shotNumber": scope["shotNumber"], **video})
        speakers = dict.fromkeys(line["speaker"] for line in shot["dialogue"])
        voices = self.input["voices"]
        if missing := speakers.keys() - voices.keys():
            return self.fail("native_voice_missing", "缺少已采用声线：" + "、".join(sorted(missing)))
        if len(speakers) > MAX_NATIVE_SPEAKERS:
            return self.fail("native_voice_limit", "同一镜的说话人超出 Seedance 2.5 音频参考上限。")
        return self.wait_for_stage("video", leaves.ShotVideo, {
            **scope, **continuation, "sceneId": shot["sceneId"], "description": shot["description"],
            "firstFrame": None if continuation else self.input["firstFrame"], "lastFrame": self.input["lastFrame"],
            "targetDurationMs": shot["estimatedDurationMs"], "dialogue": shot["dialogue"], "sound": shot["sound"],
            "voices": [{"speaker": name, "asset": voices[name]} for name in speakers],
            "nativeVideoModel": NATIVE_VIDEO_MODEL, "visualGuide": self.input["visualGuide"],
            "shotDesign": self.input["shotDesign"], "videoProducer": self.input["videoProducer"],
            "videoSelfCheck": self.input.get("videoSelfCheck", True),
        })

    def on_processing(self):
        shot = self.input["shot"]
        scope = {key: self.input[key] for key in ("episodeNumber", "shotNumber")}
        continuation = {}
        if shot.get("transition") == "continue":
            previous, = self.dependency_outputs.values()
            minimum_out = minimum_handoff_out(previous)
            out = shot.get("sourceOutMs", previous["durationMs"])
            if out < minimum_out and previous.get("nativeAudio", {}).get("hasDialogue"):
                return self.fail("invalid_continuation_out", "上一镜的原声对白没有逐句时间，请保留整镜后续拍。")
            if not minimum_out <= out <= previous["durationMs"]:
                return self.fail("invalid_continuation_out", "The previous shot cut must preserve its dialogue and stay within its video.")
            continuation = {"continuation": {
                "source": previous["video"], "durationMs": previous["durationMs"], "outMs": out,
            }}
        return self._native_video(shot, scope, continuation)


class AllShots(ShotBatch):
    task_type = "all_shots"
    leaf_task = MakeShot

    def shot_child(self, number, shot):
        depends_on = (str(number - 1),) if shot.get("transition") == "continue" else ()
        return self.child(str(number), self.leaf_task, self.shot_input(number, shot), depends_on=depends_on)

    def shot_input(self, number, shot):
        image = self.input["images"][number - 1]
        if image["image"] is None and shot["transition"] != "continue":
            raise PlanError("A cut requires an adopted first frame.")
        speakers = {line["speaker"] for line in shot["dialogue"]}
        return {
            **self.shot_scope(number), "shot": shot, "firstFrame": image["image"], "lastFrame": None,
            "visualGuide": self.input["visualGuide"],
            "voices": {name: ref for name, ref in self.input["voices"].items() if name in speakers},
            "videoProducer": self.input["videoProducer"], "shotDesign": image["design"],
            "videoSelfCheck": self.input.get("videoSelfCheck", True),
        }
