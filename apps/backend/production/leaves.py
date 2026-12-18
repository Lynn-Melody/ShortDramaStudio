from datetime import timedelta

from rest_framework.exceptions import ValidationError

from contracts import production_v1 as v1
from scheduler.tasks import BaseTask, Failed, RetryPolicy

from .completion import record_workflow_completion
from .human_review import record_hold


HUMAN_ADOPTION = "人工裁决采用"


def adoption_reason(output):
    """Name a person's override when the adopted image skipped a blocked image review."""
    candidates = output["data"].get("imageProduction", {}).get("candidates") or ()
    return HUMAN_ADOPTION if candidates and v1.force_adopted(candidates[-1]) else ""


class WorkflowLeaf(BaseTask):
    definition_version = v1.VERSION
    timeout = timedelta(minutes=30)
    retry_policy = RetryPolicy(retryable_error_codes=v1.RETRYABLE_ERROR_CODES)
    workflow_completion_handler = staticmethod(record_workflow_completion)

    metadata = ()

    def workflow_input(self):
        inputs = {key: value for key, value in self.input.items() if key not in self.metadata}
        return v1.validate_leaf_input(self.task_type, inputs)

    def on_init(self):
        self.workflow_input()

    def on_processing(self):
        return self.invoke_workflow(v1.LEAVES[self.task_type][0], self.workflow_input(), managed=True)

    def on_workflow_result(self, result):
        if isinstance(result, Failed):
            return result
        output = v1.validate_leaf_success(self.task_type, self.workflow_input(), result.output)
        return self.finish(output, reason=adoption_reason(output))


class EpisodeScript(WorkflowLeaf):
    task_type = "episode_script"
    metadata = ("positions",)


class EpisodeBreakdown(WorkflowLeaf):
    task_type = "episode_breakdown"
    metadata = ("positions", "nativeSpeakers")


class VisualAsset(WorkflowLeaf):
    metadata = ("assetPromptAgents", "characterDesign", "designReferences", "imageProduction", "humanReview")
    hold_handler = staticmethod(record_hold)

    def on_init(self):
        v1.validated(v1.GlobalVisualAssetInput, self.input)
        super().on_init()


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


class ShotImage(WorkflowLeaf):
    task_type = "shot_image"
    hold_handler = staticmethod(record_hold)
    metadata = ("shotImageAgents", "shotDesignContext", "imageProduction", "humanReview")

    def on_workflow_result(self, result):
        if isinstance(result, Failed):
            return result
        output = v1.validate_leaf_success(self.task_type, self.workflow_input(), result.output)
        identity = self.input["shotDesignContext"]["identity"]
        if any(output["data"]["design"][key] != value for key, value in identity.items()):
            raise ValidationError("Shot design must retain the fixed script and asset identity.")
        if self.input["shot"]["transition"] == "continue":
            return self.finish(output, reason="续拍首帧取自上一镜实际视频")
        return self.finish(output, reason=adoption_reason(output))


class ShotVideo(WorkflowLeaf):
    task_type = "shot_video"


class EpisodeEdit(WorkflowLeaf):
    task_type = "episode_edit"
    definition_version = "3"
