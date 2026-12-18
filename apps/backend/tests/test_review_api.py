from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import jsonschema
import pytest
import yaml
from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APIClient

from contracts import public_v1 as v1
from media.models import ExecutionUpload
from production import human_review
from production.models import HumanReview, Project
from scheduler.models import Task
from scheduler.service import Scheduler
from scheduler.tasks import TaskRegistry
from scheduler.worker import Worker
from test_human_review import StoryFixture, advance, run


pytestmark = pytest.mark.django_db(transaction=True)
REVIEWS = "/api/v1/reviews"


@pytest.fixture
def api():
    client = APIClient()
    client.force_login(get_user_model().objects.create_user("producer"))
    return client


@pytest.fixture
def held():
    scheduler = Scheduler(TaskRegistry(StoryFixture))
    schedule, task = scheduler.create_schedule(StoryFixture, {})
    project = Project.objects.create(schedule=schedule, idea="雨夜便利店\n细节")
    scheduler.set_enabled(schedule.id, True)
    worker = Worker(scheduler, advance_workflow=advance)
    run(worker)
    return project, Task.objects.get(pk=task.pk), worker


def get(api, path, status=200, **params):
    response = api.get(path, params)
    assert response.status_code == status, response.content
    return response.json()


def decide(api, review_id, status=204, **body):
    response = api.post(f"{REVIEWS}/{review_id}/decision", body, format="json")
    assert response.status_code == status, response.content
    return None if status == 204 else response.json()


def test_queue_detail_and_decision_release_the_task(api, held, settings):
    project, task, worker = held
    settings.REVIEW_REMIND_AFTER_SECONDS = 3600
    review = HumanReview.objects.get(task=task)
    HumanReview.objects.filter(pk=review.pk).update(context={
        "story": {"title": "雨夜便利店", "outline": ["第一集"]}, "aiReview": {"decision": "pass"},
    })

    assert get(api, f"{REVIEWS}/summary") == {"pendingCount": 1, "overdueCount": 0, "remindAfterSeconds": 3600}
    listed = get(api, REVIEWS)
    assert listed["nextCursor"] is None and [item["id"] for item in listed["results"]] == [str(review.pk)]
    item = listed["results"][0]
    assert (item["projectName"], item["kind"], item["title"], item["round"], item["overdue"]) == (
        "雨夜便利店", "series_story", "全剧故事定稿", 1, False)
    assert get(api, REVIEWS, kind="character_front")["results"] == []
    assert get(api, REVIEWS, projectId=str(uuid4()))["results"] == []
    assert get(api, REVIEWS, status=400, kind="nope")["kind"]

    detail = get(api, f"{REVIEWS}/{review.pk}")
    assert v1.output(v1.ReviewDetail, detail) == detail
    assert (detail["state"], detail["allowedDecisions"], detail["costlyDecisions"]) == (
        "pending", ["approve", "revise"], ["revise"])
    assert detail["story"]["title"] == "雨夜便利店" and detail["image"] is None and detail["projectPaused"] is False

    # Task tree, detail, list and project summary expose the hold; retry is refused.
    project_path = f"/api/v1/projects/{project.pk}"
    node = get(api, f"{project_path}/tasks/{task.pk}")
    assert (node["reviewPending"], node["reviewId"], node["canRetry"]) == (True, str(review.pk), False)
    assert [row["id"] for row in get(api, f"{project_path}/tasks", reviewPending="true")["results"]] == [str(task.pk)]
    assert get(api, f"{project_path}/tasks", reviewPending="false")["results"] == []
    summary = get(api, project_path)
    assert summary["reviewPendingCount"] == 1
    assert summary["humanReview"] == {"seriesStory": False, "characterFront": False, "aiReviewOverride": False}
    retried = api.post(f"{project_path}/tasks/{task.pk}/retry", format="json")
    assert retried.status_code == 409 and retried.json()["code"] == "review_pending"

    assert decide(api, review.pk, 400, decision="maybe")["decision"]
    assert decide(api, review.pk, 409, decision="revise", comment=" ")["code"] == "review_comment_required"
    assert decide(api, review.pk, 409, decision="force_adopt")["code"] == "review_decision_invalid"
    assert decide(api, review.pk, 400, decision="revise", comment="x" * 2001)["comment"]
    decide(api, review.pk, decision="approve")
    decide(api, review.pk, decision="approve")
    assert decide(api, review.pk, 409, decision="revise", comment="再改")["code"] == "review_decided"
    assert get(api, f"{REVIEWS}/{review.pk}")["state"] == "decided"
    assert get(api, f"{REVIEWS}/summary")["pendingCount"] == 0
    assert get(api, f"{project_path}/tasks/{task.pk}")["reviewPending"] is False
    run(worker)
    assert get(api, f"{project_path}/tasks/{task.pk}")["state"] == "completed"


def test_overdue_paused_and_image_reviews(api, held, settings):
    project, task, _ = held
    settings.REVIEW_REMIND_AFTER_SECONDS = 60
    review = HumanReview.objects.get(task=task)
    upload = ExecutionUpload.objects.create(
        execution_id=review.execution_id, slot="front", bucket="studio-test", object_key="front.png",
        content_type="image/png", size_bytes=10,
    )
    HumanReview.objects.filter(pk=review.pk).update(
        kind="character_front", created_at=timezone.now() - timedelta(seconds=61),
        subject={"uploadId": str(upload.pk), "assetKey": "production:character:lin"},
        context={"title": "林夏", "prompt": "正面全身", "checks": ["短发"]},
    )
    project.schedule.enabled = False
    project.schedule.save(update_fields=["enabled"])

    assert get(api, f"{REVIEWS}/summary")["overdueCount"] == 1
    with patch("production.review_queue.sign_preview",
               return_value=("https://media.test/front.png", timezone.now() + timedelta(minutes=5))):
        detail = get(api, f"{REVIEWS}/{review.pk}")
    assert detail["title"] == "人物正面基准 · 林夏" and detail["overdue"] is True and detail["projectPaused"] is True
    assert detail["image"]["uploadId"] == str(upload.pk) and detail["image"]["url"] == "https://media.test/front.png"
    assert (detail["prompt"], detail["checks"]) == ("正面全身", ["短发"])

    # A decision on a paused project is saved, and the task stays unclaimed until resume.
    decide(api, review.pk, decision="revise", comment="发色再浅一些")
    assert human_review.pending().count() == 0


def openapi_validator(name):
    """Validate a response body against the committed public contract, resolving component references."""
    spec = yaml.safe_load((Path(__file__).resolve().parents[3] / "contracts/public.yaml").read_text(encoding="utf-8"))
    schema = {**spec["components"]["schemas"][name], "components": spec["components"]}
    return jsonschema.Draft202012Validator(schema)


@pytest.mark.parametrize("kind", ["series_story", "character_front", "image_review_override"])
def test_review_details_match_the_published_schema(api, held, kind):
    _, task, _ = held
    review = HumanReview.objects.get(task=task)
    context = {"story": {"title": "雨夜"}, "aiReview": {"decision": "pass", "issues": []}} if kind == "series_story" else {
        "title": "林夏", "aiReview": None, "history": [{"source": "human", "decision": "redo"}],
    }
    HumanReview.objects.filter(pk=review.pk).update(kind=kind, context=context)
    detail = get(api, f"{REVIEWS}/{review.pk}")
    assert (detail["story"] is None) == (kind != "series_story")
    openapi_validator("ReviewDetail").validate(detail)
    openapi_validator("ReviewList").validate(get(api, REVIEWS))
    openapi_validator("ReviewSummary").validate(get(api, f"{REVIEWS}/summary"))


def test_unknown_or_retired_reviews_are_not_found(api, held):
    project, task, _ = held
    review = HumanReview.objects.get(task=task)
    assert get(api, f"{REVIEWS}/{uuid4()}", status=404)
    Project.objects.filter(pk=project.pk).update(retired_at=timezone.now())
    assert get(api, f"{REVIEWS}/{review.pk}", status=404)
    assert get(api, REVIEWS)["results"] == []
    assert decide(api, review.pk, 404, decision="approve")


def test_reviews_require_a_session():
    assert APIClient().get(REVIEWS).status_code == 403
