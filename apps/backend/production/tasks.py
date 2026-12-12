from contracts.production_v1 import (
    MAX_DURATION_MS, MAX_NATIVE_SPEAKERS, SHOT_DESIGN, SOURCED_BREAKDOWN, VERSION,
    minimum_handoff_out, production_asset_key, script_paragraphs,
)
from scheduler.tasks import BaseTask, PlanError

from . import leaves


DIALOGUE_TAIL_MS = 250
EPISODE_CONFIGURATION = (
    "episodeScriptAgents", "episodeBreakdown", "episodeAssetReviewer", "shotImageAgents", "nativeVideoModel",
    "assetPromptAgents", "imageProduction", "videoProducer", "nativeRoughCut",
)


class ProductionTask(BaseTask):
    definition_version = VERSION

    def wait_for_stage(self, key, task_class, inputs):
        previous = (self.child_keys[self.cur_step - 1],) if self.cur_step else ()
        return self.wait_for_children(
            [self.child(key, task_class, inputs, depends_on=previous)], [key], self.cur_step + 1,
        )


class ShortDrama(ProductionTask):
    task_type = "short_drama"
    stages = ("plan", "global_assets", "episodes")
    plan_task = leaves.SeriesPlan

    def on_init(self):
        self.child_keys = self.stages
        self.child_total = len(self.child_keys)

    def on_processing(self):
        if self.cur_step == 0:
            plan_input = {key: value for key, value in self.input.items() if key not in EPISODE_CONFIGURATION}
            return self.wait_for_stage("plan", self.plan_task, plan_input)
        plan = self.child_output("plan")
        if self.cur_step == 1:
            inputs = {"assets": plan["assets"], "visualGuide": plan["visualGuide"]}
            if "characterDesigns" in plan:
                inputs["characterDesigns"] = plan["characterDesigns"]
            if reviewer := self.input.get("imageReviewer"):
                inputs["imageReviewer"] = reviewer
                if prompt_agents := self.input.get("assetPromptAgents"):
                    inputs["assetPromptAgents"] = prompt_agents
            if policy := self.input.get("imageProduction"):
                inputs["imageProduction"] = policy
            if self.input.get("characterVoices"):
                inputs["voices"] = [
                    {"title": role["name"], "description": role["voiceDescription"]}
                    for role in plan.get("characters", ()) if "voiceDescription" in role
                ]
            return self.wait_for_stage("global_assets", GlobalAssets, inputs)
        if self.cur_step == 2:
            assets = self.child_output("global_assets")
            inputs = {"plan": plan, "versions": assets["versions"]}
            if self.input.get("nativeVideoModel"):
                inputs["voices"] = assets.get("voices", {})
            inputs.update({key: self.input[key] for key in EPISODE_CONFIGURATION if key in self.input})
            return self.wait_for_stage("episodes", AllEpisodes, inputs)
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
                if context.get("assetPromptAgents", {}).get("writerVersion"):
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
        if "characterDesigns" in plan:
            episode_input["characterDesigns"] = plan["characterDesigns"]
        if "voices" in self.input:
            episode_input["voices"] = self.input["voices"]
        if handoff:
            episode_input["previousEpisodeHandoff"] = handoff
        episode_input.update({key: self.input[key] for key in EPISODE_CONFIGURATION if key in self.input})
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
            if bindings := self.input.get("episodeScriptAgents"):
                script_input["episodeScriptAgents"] = bindings
            return self.wait_for_stage("script", leaves.EpisodeScript, script_input)
        if self.cur_step == 1:
            breakdown_input = {
                **scope, "script": self.child_output("script")["script"], "visualGuide": guide,
                "assets": self.input["assets"],
            }
            if config := self.input.get("episodeBreakdown"):
                breakdown_input["episodeBreakdownAgents"] = config["agents"]
                breakdown_input["maxShotDurationMs"] = config["maxShotDurationMs"]
                if self.input.get("shotImageAgents", {}).get("designVersion") == SHOT_DESIGN:
                    breakdown_input["breakdownVersion"] = SOURCED_BREAKDOWN
                if config.get("sessionByEpisode"):
                    breakdown_input["directorSessionByEpisode"] = True
                if "characterDesigns" in self.input:
                    breakdown_input["characterDesigns"] = self.input["characterDesigns"]
                if "voices" in self.input:
                    breakdown_input["nativeSpeakers"] = list(self.input["voices"])
            return self.wait_for_stage("breakdown", leaves.EpisodeBreakdown, breakdown_input)
        breakdown = self.child_output("breakdown")
        if self.cur_step == 2:
            asset_input = {
                **scope, "assets": breakdown["assets"], "visualGuide": guide,
            }
            if reviewer := self.input.get("episodeAssetReviewer"):
                asset_input["imageReviewer"] = reviewer
                if prompt_agents := self.input.get("assetPromptAgents"):
                    asset_input["assetPromptAgents"] = prompt_agents
                    if prompt_agents.get("writerVersion"):
                        asset_input["characterDesigns"] = self.input.get("characterDesigns", [])
                        references = {}
                        for asset in self.input["assets"]:
                            if (character_id := asset.get("characterId")) and asset["assetKey"] in self.input["versions"]:
                                references.setdefault(character_id, self.input["versions"][asset["assetKey"]])
                        asset_input["characterReferences"] = references
            if policy := self.input.get("imageProduction"):
                asset_input["imageProduction"] = policy
            return self.wait_for_stage("assets", EpisodeAssets, asset_input)
        versions = {**self.input["versions"], **self.child_output("assets")["versions"]}
        if self.cur_step == 3:
            image_input = {
                **scope, "shots": breakdown["shots"], "visualGuide": guide, "versions": versions,
            }
            if agents := self.input.get("shotImageAgents"):
                image_input["shotImageAgents"] = agents
                if agents.get("designVersion") == SHOT_DESIGN:
                    image_input["scriptParagraphs"] = [
                        {"number": number, "text": text}
                        for number, text in script_paragraphs(self.child_output("script")["script"])
                    ]
                    image_input["assetSpecs"] = {
                        asset["assetKey"]: asset for asset in (*self.input["assets"], *breakdown["assets"])
                    }
            if policy := self.input.get("imageProduction"):
                image_input["imageProduction"] = policy
            return self.wait_for_stage("images", AllShotImages, image_input)
        if self.cur_step == 4:
            shot_input = {**scope, "shots": breakdown["shots"], "images": self.child_output("images")["shots"]}
            if model := self.input.get("nativeVideoModel"):
                shot_input.update(nativeVideoModel=model, voices=self.input["voices"], visualGuide=guide)
                if producer := self.input.get("videoProducer"):
                    shot_input["videoProducer"] = producer
            return self.wait_for_stage("shots", AllShots, shot_input)
        if self.cur_step == 5:
            edit_task = leaves.EpisodeEdit
            if self.input.get("nativeVideoModel"):
                edit_task = leaves.NativeRoughCut if self.input.get("nativeRoughCut") else leaves.EpisodeEditPlaceholder
            return self.wait_for_stage("edit", edit_task, {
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
        agents = self.input.get("shotImageAgents")
        professional = bool(agents and agents.get("designVersion") == SHOT_DESIGN)
        keys = dict.fromkeys([shot["sceneId"], *shot["assetKeys"]])
        if agents and not professional and shot.get("transition") == "continue":
            keys = ()
        inputs = {
            **self.shot_scope(number),
            "shot": {key: value for key, value in shot.items() if key != "sourceParagraphs"} if professional else shot,
            "visualGuide": self.input["visualGuide"],
            "assets": [self.input["versions"][key] for key in keys],
        }
        if agents:
            inputs["shotImageAgents"] = agents
        if professional:
            inputs["shotDesignContext"] = self.design_context(number, shot, keys)
            if policy := self.input.get("imageProduction"):
                inputs["imageProduction"] = policy
        return inputs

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
    stages = ("dialogue", "video", "sound")

    def on_init(self):
        self.child_keys = ("video",) if self.input.get("nativeVideoModel") else self.stages
        self.child_total = len(self.child_keys)

    def _native_video(self, shot, scope, continuation):
        if self.cur_step:
            video = dict(self.child_output("video"))
            video.pop("videoProduction", None)
            return self.finish({"shotNumber": scope["shotNumber"], "dialogue": [], "sound": [], **video})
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
            "nativeVideoModel": self.input["nativeVideoModel"], "visualGuide": self.input["visualGuide"],
            **{key: self.input[key] for key in ("shotDesign", "videoProducer") if key in self.input},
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
        if self.input.get("nativeVideoModel"):
            return self._native_video(shot, scope, continuation)
        if self.cur_step == 0:
            return self.wait_for_stage("dialogue", leaves.ShotDialogue, {**scope, "dialogue": shot["dialogue"]})

        dialogue = self.child_output("dialogue")["dialogue"]
        if self.cur_step == 1:
            duration = shot["estimatedDurationMs"]
            if dialogue:
                duration = max(duration, min(MAX_DURATION_MS, dialogue[-1]["endMs"] + DIALOGUE_TAIL_MS))
            return self.wait_for_children(
                [
                    self.child("video", leaves.ShotVideo, {
                        **scope, **continuation, "sceneId": shot["sceneId"], "description": shot["description"],
                        "firstFrame": None if continuation else self.input["firstFrame"],
                        "lastFrame": self.input["lastFrame"],
                        "lipSync": [line for line in dialogue if line["delivery"] == "lip_sync"],
                        "targetDurationMs": duration,
                    }, depends_on=("dialogue",)),
                    self.child("sound", leaves.ShotSound, {
                        **scope, "sound": shot["sound"], "targetDurationMs": duration,
                    }, depends_on=("dialogue",)),
                ],
                ["video", "sound"],
                next_step=2,
            )
        return self.finish({
            "shotNumber": scope["shotNumber"], "dialogue": dialogue,
            **self.child_output("video"), **self.child_output("sound"),
        })


class AllShots(ShotBatch):
    task_type = "all_shots"
    leaf_task = MakeShot

    def shot_child(self, number, shot):
        depends_on = (str(number - 1),) if shot.get("transition") == "continue" else ()
        return self.child(str(number), self.leaf_task, self.shot_input(number, shot), depends_on=depends_on)

    def shot_input(self, number, shot):
        shots = self.input["shots"]
        images = self.input["images"]
        first_frame = images[number - 1]["image"]
        if first_frame is None and shot.get("transition") != "continue":
            raise PlanError("A cut requires an adopted first frame.")
        legacy_tail = "transition" not in shot and number < len(shots) and shot["sceneId"] == shots[number]["sceneId"]
        inputs = {
            **self.shot_scope(number), "shot": shot,
            "firstFrame": first_frame,
            "lastFrame": images[number]["image"] if legacy_tail else None,
        }
        if model := self.input.get("nativeVideoModel"):
            speakers = {line["speaker"] for line in shot["dialogue"]}
            inputs.update(
                nativeVideoModel=model, visualGuide=self.input["visualGuide"],
                voices={name: ref for name, ref in self.input["voices"].items() if name in speakers},
            )
            if producer := self.input.get("videoProducer"):
                inputs["videoProducer"] = producer
            if design := images[number - 1].get("design"):
                inputs["shotDesign"] = design
        return inputs
