from datetime import timedelta

import pytest
from django.db.models.functions import Now
from django.utils import timezone

from production import human_review
from production.models import HumanReview, Project
from production.services import create_project
from scheduler.models import Dispatch, Task, TaskState
from scheduler.service import Scheduler
from scheduler.tasks import BaseTask, Completed, TaskRegistry
from scheduler.worker import Worker


pytestmark = pytest.mark.django_db(transaction=True)


class StoryFixture(BaseTask):
    task_type = "test.review_story"
    timeout = timedelta(minutes=1)
    hold_handler = staticmethod(human_review.record_hold)

    def on_processing(self):
        return self.invoke_workflow("review_fixture", self.input, managed=True)


def advance(request, inputs, checkpoint):
    """Draft, hold for review, then follow the decision: approve completes, revise holds a new round."""
    review = human_review.decided_review(checkpoint)
    if review is None:
        return human_review.await_review({"draft": 1}, "series_story", subject={"draft": 1})
    if review.decision == "approve":
        return Completed({"draft": checkpoint["draft"]})
    draft = checkpoint["draft"] + 1
    return human_review.await_review(
        {"draft": draft}, "series_story", subject={"draft": draft},
        context={"comment": review.comment}, round=review.round + 1,
    )


@pytest.fixture
def scheduler():
    return Scheduler(TaskRegistry(StoryFixture))


def run(worker):
    for _ in range(30):
        if not worker.tick():
            if not Dispatch.objects.filter(delivered_at__isnull=True, available_at__gt=Now()).update(available_at=Now()):
                return
    pytest.fail("Worker did not reach idle")


@pytest.fixture
def held(scheduler):
    schedule, task = scheduler.create_schedule(StoryFixture, {})
    project = Project.objects.create(schedule=schedule, idea="idea")
    scheduler.set_enabled(schedule.id, True)
    worker = Worker(scheduler, advance_workflow=advance)
    run(worker)
    return project, task, worker


def test_revise_then_approve_records_each_round_and_resumes_the_workflow(held, scheduler):
    project, task, worker = held
    first = HumanReview.objects.get(task=task)
    assert (first.state, first.kind, first.round, first.subject) == ("pending", "series_story", 1, {"draft": 1})
    assert list(human_review.pending()) == [first]

    human_review.decide(project, first.pk, "revise", "  更紧凑  ", scheduler=scheduler)
    first.refresh_from_db()
    assert (first.state, first.decision, first.comment) == ("decided", "revise", "更紧凑")
    # Repeating the saved decision is accepted; a different one conflicts.
    human_review.decide(project, first.pk, "revise", "更紧凑", scheduler=scheduler)
    with pytest.raises(human_review.ReviewConflict) as conflict:
        human_review.decide(project, first.pk, "approve", scheduler=scheduler)
    assert conflict.value.code == "review_decided"

    run(worker)
    second = HumanReview.objects.get(task=task, state="pending")
    assert (second.round, second.subject, second.context) == (2, {"draft": 2}, {"comment": "更紧凑"})
    human_review.decide(project, second.pk, "approve", scheduler=scheduler)
    run(worker)
    task.refresh_from_db()
    assert task.state == TaskState.COMPLETED and task.output == {"draft": 2}
    assert not human_review.pending().exists()


@pytest.mark.parametrize(("decision", "comment", "code"), [
    ("force_adopt", "", "review_decision_invalid"),
    ("revise", "   ", "review_comment_required"),
])
def test_invalid_decisions_leave_the_task_held(held, scheduler, decision, comment, code):
    project, task, _ = held
    review = HumanReview.objects.get(task=task)
    with pytest.raises(human_review.ReviewConflict) as conflict:
        human_review.decide(project, review.pk, decision, comment, scheduler=scheduler)
    assert conflict.value.code == code
    task.refresh_from_db()
    assert task.hold_reason == "human_review"


def test_a_review_no_longer_holding_its_task_is_stale(held, scheduler):
    project, task, _ = held
    review = HumanReview.objects.get(task=task)
    Task.objects.filter(pk=task.pk).update(hold_reason="")
    assert not human_review.pending().exists()
    with pytest.raises(human_review.ReviewConflict) as conflict:
        human_review.decide(project, review.pk, "approve", scheduler=scheduler)
    assert conflict.value.code == "review_stale"


def test_summary_counts_overdue_reviews(held, settings):
    settings.REVIEW_REMIND_AFTER_SECONDS = 60
    assert human_review.summary() == {"pendingCount": 1, "overdueCount": 0, "remindAfterSeconds": 60}
    HumanReview.objects.update(created_at=timezone.now() - timedelta(seconds=61))
    assert human_review.summary()["overdueCount"] == 1
    assert human_review.is_overdue(HumanReview.objects.get())


def test_new_projects_freeze_the_enabled_review_nodes(settings):
    settings.HUMAN_REVIEW = frozenset({"seriesStory"})
    _, root = create_project("一个想法")
    assert root.input["humanReview"] == {"seriesStory": True, "characterFront": False, "aiReviewOverride": False}
    settings.HUMAN_REVIEW = frozenset()
    _, replay = create_project("一个想法", project_id=root.schedule_id)
    assert replay.input["humanReview"]["seriesStory"] is True
    assert human_review.enabled(root.input, "seriesStory")
    assert not human_review.enabled({}, "seriesStory")


def test_image_reviews_stop_offering_paid_rework_after_the_round_cap(held, scheduler):
    project, task, _ = held
    review = HumanReview.objects.get(task=task)
    HumanReview.objects.filter(pk=review.pk).update(kind="image_review_override", round=human_review.MAX_IMAGE_ROUNDS)
    review.refresh_from_db()
    assert human_review.allowed_decisions(review) == ("force_adopt", "keep_blocked")
    with pytest.raises(human_review.ReviewConflict) as conflict:
        human_review.decide(project, review.pk, "redo", "再来一次", scheduler=scheduler)
    assert conflict.value.code == "review_decision_invalid"
    human_review.decide(project, review.pk, "keep_blocked", scheduler=scheduler)
