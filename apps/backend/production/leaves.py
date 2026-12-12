from datetime import timedelta

from rest_framework.exceptions import ValidationError

from contracts import production_v1 as v1
from scheduler.tasks import BaseTask, Completed, Failed, RetryPolicy

from .completion import record_workflow_completion


class WorkflowLeaf(BaseTask):
    definition_version = v1.VERSION
    timeout = timedelta(minutes=30)
    retry_policy = RetryPolicy(retryable_error_codes=v1.RETRYABLE_ERROR_CODES)
    workflow_completion_handler = staticmethod(record_workflow_completion)

    def workflow_input(self):
        return v1.validate_leaf_input(self.task_type, self.input)

    def on_init(self):
        self.workflow_input()

    def on_processing(self):
        return self.invoke_workflow(v1.LEAVES[self.task_type][0], self.workflow_input())

    def on_workflow_result(self, result):
        if isinstance(result, Failed):
            return result
        return self.finish(v1.validate_leaf_success(self.task_type, self.workflow_input(), result.output))


class SeriesPlan(WorkflowLeaf):
    task_type = "series_plan"


class ManagedEpisodeLeaf(WorkflowLeaf):
    @property
    def workflow_metadata(self):
        return (self.binding_field,)

    def workflow_input(self):
        inputs = {key: value for key, value in self.input.items() if key not in self.workflow_metadata}
        return v1.validate_leaf_input(self.task_type, inputs)

    def on_processing(self):
        if self.binding_field in self.input:
            return self.invoke_workflow(self.task_type, self.workflow_input(), managed=True)
        return super().on_processing()


class EpisodeScript(ManagedEpisodeLeaf):
    task_type = "episode_script"
    binding_field = "episodeScriptAgents"


class EpisodeBreakdown(ManagedEpisodeLeaf):
    task_type = "episode_breakdown"
    binding_field = "episodeBreakdownAgents"

    @property
    def workflow_metadata(self):
        return (*super().workflow_metadata, "nativeSpeakers", "directorSessionByEpisode", "breakdownVersion")

    def on_workflow_result(self, result):
        if self.input.get("breakdownVersion") == v1.SOURCED_BREAKDOWN and isinstance(result, Completed):
            output = v1.validate_leaf_success(
                self.task_type, self.workflow_input(), result.output, data_serializer=v1.SourcedEpisodeBreakdownData,
            )
            v1.validate_breakdown_sources(output["data"]["shots"], self.input["script"])
            outcome = self.finish(output)
        else:
            outcome = super().on_workflow_result(result)
        if self.binding_field in self.input and isinstance(outcome, Completed):
            if any("transition" not in shot for shot in outcome.output["data"]["shots"]):
                raise ValidationError({"shots": "Each shot in a v2 episode breakdown must specify its transition."})
        return outcome


class VisualAsset(WorkflowLeaf):
    def workflow_input(self):
        if "imageReviewer" not in self.input:
            return super().workflow_input()
        inputs = v1.validated(v1.GlobalVisualAssetInput, self.input)
        inputs.pop("imageReviewer")
        for key in ("assetPromptAgents", "characterDesign", "designReferences", "imageProduction"):
            inputs.pop(key, None)
        return v1.validate_leaf_input(self.task_type, inputs)

    def on_processing(self):
        if "imageReviewer" in self.input:
            return self.invoke_workflow("global_visual_asset", self.workflow_input(), managed=True)
        return super().on_processing()

    def on_workflow_result(self, result):
        if "imageProduction" not in self.input or isinstance(result, Failed):
            return super().on_workflow_result(result)
        return self.finish(v1.validate_leaf_success(
            self.task_type, self.workflow_input(), result.output, data_serializer=v1.ImageProductionSelectedSlot,
        ))


class CharacterAsset(VisualAsset):
    task_type = "character_asset"


class SceneAsset(VisualAsset):
    task_type = "scene_asset"


class PropAsset(VisualAsset):
    task_type = "prop_asset"


VISUAL_ASSETS = {"character": CharacterAsset, "scene": SceneAsset, "prop": PropAsset}


class CharacterVoice(BaseTask):
    task_type = "character_voice"
    timeout = timedelta(days=3)
    retry_policy = RetryPolicy(max_delay=timedelta(seconds=15))

    def on_processing(self):
        return self.invoke_workflow(self.task_type, self.input, managed=True)


class ShotImage(ManagedEpisodeLeaf):
    task_type = "shot_image"
    binding_field = "shotImageAgents"

    @property
    def workflow_metadata(self):
        return (*super().workflow_metadata, "shotDesignContext", "imageProduction")

    def on_processing(self):
        if (self.binding_field in self.input and "shotDesignContext" not in self.input
                and self.input["shot"].get("transition") == "continue"):
            return self.finish({"image": None}, reason="续拍首帧取自上一镜实际视频")
        return super().on_processing()

    def on_workflow_result(self, result):
        if "shotDesignContext" not in self.input or isinstance(result, Failed):
            return super().on_workflow_result(result)
        output = v1.validated(v1.Success, result.output)
        design = v1.validated(v1.AdoptedShotDesign, output["data"].pop("design"))
        if self.input["shot"]["transition"] == "continue":
            if output["outputs"] or output["data"]:
                raise ValidationError("A continuation design does not produce an image.")
            reason = "续拍首帧取自上一镜实际视频"
        else:
            serializer = v1.ImageProductionSelectedSlot if "imageProduction" in self.input else None
            output = v1.validate_leaf_success(self.task_type, self.workflow_input(), output, data_serializer=serializer)
            reason = ""
        return self.finish({**output, "data": {**output["data"], "design": design}}, reason=reason)


class ShotDialogue(WorkflowLeaf):
    task_type = "shot_dialogue"

    def on_init(self):
        v1.validated(v1.DialogueTaskInput, self.input)

    def on_processing(self):
        if not self.input["dialogue"]:
            return self.finish({"dialogue": []}, reason="No dialogue in shot")
        return super().on_processing()


class ShotVideo(WorkflowLeaf):
    task_type = "shot_video"

    def workflow_input(self):
        if "nativeVideoModel" in self.input:
            return v1.validated(v1.NativeVideoInput, self.input)
        return super().workflow_input()

    def on_processing(self):
        if "nativeVideoModel" in self.input:
            return self.invoke_workflow("native_shot_video", self.workflow_input(), managed=True)
        return super().on_processing()


class ShotSound(WorkflowLeaf):
    task_type = "shot_sound"


class EpisodeEdit(WorkflowLeaf):
    task_type = "episode_edit"


class NativeRoughCut(EpisodeEdit):
    definition_version = "3"

    def on_processing(self):
        return self.invoke_workflow("native_rough_cut", self.workflow_input(), managed=True)


class EpisodeEditPlaceholder(BaseTask):
    task_type = "episode_edit"
    definition_version = "2"

    def on_init(self):
        v1.validate_leaf_input(self.task_type, self.input)

    def on_processing(self):
        return self.finish(reason="剪辑与合成待开发，当前只生成分镜视频。")
