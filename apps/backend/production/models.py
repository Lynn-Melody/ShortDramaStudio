from django.db import models
from django.db.models import Q


class Project(models.Model):
    schedule = models.OneToOneField("scheduler.Schedule", on_delete=models.CASCADE, primary_key=True)
    retired_at = models.DateTimeField(null=True, editable=False)
    idea = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)
    title = models.CharField(max_length=200, blank=True)
    plan = models.JSONField(null=True)


class Episode(models.Model):
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="episodes")
    number = models.PositiveIntegerField()
    title = models.CharField(max_length=200)
    outline = models.TextField()
    script = models.TextField(blank=True)
    deliveries = models.JSONField(default=dict)

    class Meta:
        ordering = ("number",)
        constraints = [
            models.UniqueConstraint(fields=("project", "number"), name="production_unique_episode_number"),
            models.CheckConstraint(condition=Q(number__gt=0), name="production_positive_episode_number"),
        ]


class Shot(models.Model):
    episode = models.ForeignKey(Episode, on_delete=models.CASCADE, related_name="shots")
    number = models.PositiveIntegerField()
    spec = models.JSONField()
    image = models.JSONField(null=True)
    dialogue = models.JSONField(default=list)
    video = models.JSONField(null=True)
    sound = models.JSONField(default=list)

    class Meta:
        ordering = ("number",)
        constraints = [
            models.UniqueConstraint(fields=("episode", "number"), name="production_unique_shot_number"),
            models.CheckConstraint(condition=Q(number__gt=0), name="production_positive_shot_number"),
        ]


class VideoSubmission(models.Model):
    """A durable intent for each non-idempotent video request, independent of Agent calls."""

    execution = models.ForeignKey("scheduler.Execution", on_delete=models.CASCADE)
    step = models.CharField(max_length=50)
    parameters = models.JSONField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("execution", "step"), name="production_unique_video_submission"),
        ]


class CharacterVoiceDecision(models.Model):
    execution = models.OneToOneField("scheduler.Execution", on_delete=models.CASCADE, primary_key=True)
    version = models.ForeignKey("media.AssetVersion", on_delete=models.CASCADE, null=True)


class HumanReview(models.Model):
    """A person's decision on the output a held task is waiting for. Reviewer identity is not kept."""

    class Kind(models.TextChoices):
        SERIES_STORY = "series_story"
        CHARACTER_FRONT = "character_front"
        IMAGE_REVIEW_OVERRIDE = "image_review_override"

    class State(models.TextChoices):
        PENDING = "pending"
        DECIDED = "decided"
        SUPERSEDED = "superseded"

    id = models.UUIDField(primary_key=True, editable=False)
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="reviews")
    task = models.ForeignKey("scheduler.Task", on_delete=models.CASCADE, related_name="+")
    execution = models.OneToOneField("scheduler.Execution", on_delete=models.CASCADE, related_name="+")
    kind = models.CharField(max_length=30, choices=Kind)
    round = models.PositiveIntegerField()
    subject = models.JSONField()
    context = models.JSONField(default=dict)
    state = models.CharField(max_length=10, choices=State, default=State.PENDING)
    decision = models.CharField(max_length=20, blank=True)
    comment = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    decided_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=("task",), condition=Q(state="pending"), name="production_one_pending_review"),
            models.CheckConstraint(condition=Q(round__gt=0), name="production_positive_review_round"),
        ]
        indexes = [models.Index(fields=("state", "created_at"))]
