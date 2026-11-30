import uuid

from django.db import models
from django.db.models import Q
from django.utils import timezone


ACTIVE = ("queued", "running", "reconciling")
UNSETTLED = ("intent", "submitted", "unknown", "disputed")



def unresolved_attempts():
    return Q(state__in=UNSETTLED) | (
        ~Q(state="resolved") & (Q(registration_error__gt="") | (Q(job_id__gt="") & Q(registered=False)))
    )


class Agent(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    started = models.BooleanField(default=False)
    config_version = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(default=timezone.now)


class AgentConfig(models.Model):
    agent = models.ForeignKey(Agent, on_delete=models.CASCADE, related_name="configs")
    version = models.PositiveIntegerField()
    name = models.CharField(max_length=200)
    model_key = models.CharField(max_length=100)
    model_name = models.CharField(max_length=200)
    prompt = models.TextField()
    skill_ids = models.JSONField(default=list)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("agent", "version"), name="agent_config_version_unique")]


class Skill(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    version = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(default=timezone.now)


class SkillVersion(models.Model):
    skill = models.ForeignKey(Skill, on_delete=models.CASCADE, related_name="versions")
    version = models.PositiveIntegerField()
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    content = models.TextField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=("skill", "version"), name="skill_version_unique")]


class Mount(models.Model):
    agent = models.ForeignKey(Agent, on_delete=models.CASCADE, related_name="mounts")
    skill = models.ForeignKey(Skill, on_delete=models.PROTECT, related_name="mounts")

    class Meta:
        constraints = [models.UniqueConstraint(fields=("agent", "skill"), name="agent_skill_unique")]


class Session(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    agent = models.ForeignKey(Agent, on_delete=models.CASCADE, related_name="sessions")
    name = models.CharField(max_length=200)
    next_turn = models.PositiveIntegerField(default=1)
    last_activity = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("agent", "name"), name="agent_session_name_unique")]
        indexes = [models.Index(fields=("agent", "-last_activity", "-id"))]


class ExecutionFence(models.Model):
    """Serializes new intents, execution freeze, and idempotency arbitration."""

    id = models.UUIDField(primary_key=True, editable=False)
    project_id = models.UUIDField()
    task_id = models.UUIDField()
    caller = models.CharField(max_length=50)
    frozen = models.BooleanField(default=False)


class RequestReceipt(models.Model):
    """Survives history deletion to reject late retransmission of an accepted step."""

    execution = models.ForeignKey(ExecutionFence, on_delete=models.CASCADE, related_name="receipts")
    step_key = models.CharField(max_length=100)
    digest = models.CharField(max_length=64)
    deleted_at = models.DateTimeField(null=True)
    expires_at = models.DateTimeField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=("execution", "step_key"), name="agent_execution_step_unique")]


class Pool(models.Model):
    key = models.CharField(max_length=200, primary_key=True)
    last_claimed = models.DateTimeField(null=True)


class PoolProject(models.Model):
    pool = models.ForeignKey(Pool, on_delete=models.CASCADE, related_name="projects")
    project_id = models.UUIDField()
    last_claimed = models.DateTimeField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=("pool", "project_id"), name="agent_pool_project_unique")]


class Run(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    turn_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    receipt = models.OneToOneField(RequestReceipt, on_delete=models.PROTECT, related_name="run")
    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="runs")
    pool = models.ForeignKey(Pool, on_delete=models.PROTECT, related_name="runs")
    turn_no = models.PositiveIntegerField()
    status = models.CharField(max_length=20, default="queued")
    snapshot = models.JSONField()
    created_at = models.DateTimeField(default=timezone.now)
    deadline = models.DateTimeField()
    finished_at = models.DateTimeField(null=True)
    result = models.JSONField(null=True)
    reply = models.TextField(null=True)
    error = models.JSONField(null=True)
    generation = models.PositiveIntegerField(default=0)
    lease_until = models.DateTimeField(null=True)
    next_action_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("session", "turn_no"), name="agent_session_turn_unique")]
        indexes = [models.Index(fields=("pool", "status", "next_action_at")), models.Index(fields=("deadline",),
                                                                                          condition=Q(status="queued"),
                                                                                          name="agent_queued_deadline")]


class Attempt(models.Model):
    """Durable intent and optional provider evidence for one logical call."""

    run = models.ForeignKey(Run, on_delete=models.CASCADE, related_name="attempts")
    phase = models.CharField(max_length=20)
    key = models.UUIDField(default=uuid.uuid4, unique=True)
    generation = models.PositiveIntegerField()
    state = models.CharField(max_length=20, default="intent")
    created_at = models.DateTimeField(default=timezone.now)
    manifest = models.JSONField(default=dict)
    job_id = models.CharField(max_length=200, blank=True)
    registered = models.BooleanField(default=False)
    conflicting_job_ids = models.JSONField(default=list)
    response = models.JSONField(null=True)
    usage = models.JSONField(default=dict)
    registration_error = models.CharField(max_length=80, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("run", "phase"), name="agent_run_phase_unique")]


class Summary(models.Model):
    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="summaries")
    through_turn = models.PositiveIntegerField()
    source_turns = models.JSONField()
    model_key = models.CharField(max_length=100)
    template_version = models.PositiveIntegerField()
    text = models.TextField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=("session", "through_turn", "model_key", "template_version"),
                                               name="agent_summary_source_unique")]
