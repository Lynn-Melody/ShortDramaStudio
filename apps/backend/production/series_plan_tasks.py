from datetime import timedelta

from contracts import production_v1 as v1
from scheduler.tasks import BaseTask, Failed, RetryPolicy

from .completion import publish_series_plan
from .human_review import record_hold


class ProductionTask(BaseTask):
    definition_version = v1.VERSION

    def wait_for_stage(self, key, task_class, inputs):
        previous = (self.child_keys[self.cur_step - 1],) if self.cur_step else ()
        return self.wait_for_children(
            [self.child(key, task_class, inputs, depends_on=previous)], [key], self.cur_step + 1,
        )


class PlanningPhase(ProductionTask):
    timeout = timedelta(minutes=30)
    retry_policy = RetryPolicy(retryable_error_codes=v1.RETRYABLE_ERROR_CODES)

    def on_processing(self):
        # Platform settings stay out of the fixed input the Agents read.
        fixed_input = {key: value for key, value in self.input.items() if key not in ("positions", "humanReview")}
        return self.invoke_workflow(self.task_type, fixed_input, managed=True)

    def on_workflow_result(self, result):
        if isinstance(result, Failed):
            return result
        return self.finish(v1.validated(self.output_contract, result.output))


class SeriesStory(PlanningPhase):
    task_type = "series_story"
    output_contract = v1.SeriesStoryData
    hold_handler = staticmethod(record_hold)


class SeriesVisualPlan(PlanningPhase):
    task_type = "series_visual_plan"
    output_contract = v1.SeriesVisualPlanData


class SeriesPlan(ProductionTask):
    task_type = "series_plan"
    definition_version = "3"
    stages = ("story", "visual")
    local_completion_handler = staticmethod(publish_series_plan)

    def on_init(self):
        self.child_keys = self.stages
        self.child_total = len(self.stages)

    def on_processing(self):
        if self.cur_step == 0:
            return self.wait_for_stage("story", SeriesStory, self.input)
        story = self.child_output("story")
        if self.cur_step == 1:
            inputs = {key: value for key, value in self.input.items() if key != "humanReview"}
            return self.wait_for_stage("visual", SeriesVisualPlan, {**inputs, "plan": story})
        plan = {**story, **self.child_output("visual")}
        return self.finish(v1.validated(v1.SeriesPlanData, plan))
