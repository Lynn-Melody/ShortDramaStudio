"""Agent service run and reconciliation wire contract."""

from rest_framework import serializers as s
from rest_framework.exceptions import ValidationError

from .agent_management_v1 import POSITIONS, RUN_STATES, AgentTurnError
from .production_v1 import AssetRef, Identifier, Object, Text, UUID, positive
from .workflow_v1 import ExecutionIdentity, ExecutionScope


# Internal image checks share one independently managed position.
RUN_POSITIONS = {
    **{role: role for role in POSITIONS if role not in ("sound_director", "quality_reviewer")},
    "image_reviewer": "quality_reviewer", "image_prompt_reviewer": "quality_reviewer",
}


class AgentRunRequest(ExecutionIdentity):
    deadlineAt = s.DateTimeField()
    stepKey = Identifier()
    stepVersion = Identifier()
    agentId = UUID()
    role = s.ChoiceField(choices=tuple(RUN_POSITIONS))
    sessionName = Text(max_length=200)
    prompt = Text(max_length=50000)
    inputRefs = AssetRef(many=True, max_length=100, required=False, default=list)
    preserveTurns = s.ListField(child=positive(), max_length=50, required=False, default=list)

    def validate_inputRefs(self, values):
        if len({(v["assetKey"], v["kind"], v["versionId"]) for v in values}) != len(values):
            raise ValidationError("Input references must be unique.")
        return values

    def validate_preserveTurns(self, values):
        if len(set(values)) != len(values):
            raise ValidationError("Turn numbers must be unique.")
        return sorted(values)


class RunResult(Object):
    schemaVersion = s.CharField()
    data = s.DictField()


class AgentRun(Object):
    id = s.UUIDField()
    agentId = s.UUIDField()
    sessionId = s.UUIDField()
    turnId = s.UUIDField()
    turnNo = s.IntegerField()
    status = s.ChoiceField(choices=RUN_STATES)
    deadlineAt = s.DateTimeField()
    result = RunResult(allow_null=True)
    error = AgentTurnError(allow_null=True)


class AgentRunProblem(Object):
    code = s.CharField(required=False)
    detail = s.CharField()


class AgentRunLookup(ExecutionScope):
    pass


class AttemptEvidence(Object):
    attemptId = s.UUIDField()
    runId = s.UUIDField()
    phase = s.CharField()
    provider = s.CharField()
    stepKey = s.CharField()
    state = s.CharField()
    jobId = s.CharField(allow_blank=True)
    registered = s.BooleanField()
    registrationError = s.CharField(allow_blank=True)
    conflictingJobIds = s.ListField(child=s.CharField())
    liveLease = s.BooleanField()


class AgentExecutionEvidence(Object):
    frozen = s.BooleanField()
    requestsSettled = s.BooleanField()
    runs = AgentRun(many=True)
    attempts = AttemptEvidence(many=True)


class AgentAttemptResolution(ExecutionIdentity):
    evidence = s.ChoiceField(choices=["no_job", "job_inactive", "registration_conflict"])
    submissionClosed = s.BooleanField(help_text="Verified that the sender stopped or the provider key cannot submit.")
    jobId = Text(max_length=200, required=False, trim_whitespace=False)
    jobIds = s.ListField(child=Text(max_length=200, trim_whitespace=False), max_length=100, required=False)

    def validate(self, attrs):
        if self.initial_data.get("submissionClosed") is not True:
            raise ValidationError({"submissionClosed": "Confirmation requires a closed submission."})
        expected = {"no_job": set(), "job_inactive": {"jobId"}, "registration_conflict": {"jobIds"}}
        if (attrs.keys() & {"jobId", "jobIds"}) != expected[attrs["evidence"]]:
            raise ValidationError("Only supply the job evidence required by this resolution.")
        jobs = attrs.get("jobIds", [])
        if "jobIds" in attrs and (not jobs or len(jobs) != len(set(jobs))):
            raise ValidationError({"jobIds": "Provide all known jobs without duplicates."})
        return attrs
