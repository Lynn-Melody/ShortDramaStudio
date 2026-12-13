from rest_framework import serializers as s
from rest_framework.exceptions import ValidationError

from .production_v1 import VERSION, Identifier, Object, Text, UUID, ordered_unique


class ExecutionScope(Object):
    projectId = UUID()
    taskId = UUID()
    schemaVersion = s.ChoiceField(choices=[VERSION])

    def validate_schemaVersion(self, value):
        if not isinstance(self.initial_data["schemaVersion"], str):
            raise ValidationError("Expected a version string.")
        return value


class ExecutionIdentity(ExecutionScope):
    executionId = UUID()


class ProviderJob(Object):
    provider = Identifier()
    jobId = Text(max_length=300, trim_whitespace=False)


class ProviderJobRegistration(ExecutionIdentity, ProviderJob):
    pass


class ProviderJobSnapshot(ProviderJob):
    stepKey = Identifier()


class ProviderCheckSnapshot(Object):
    pending = s.BooleanField()
    agentRequestsReserved = s.BooleanField(required=False, help_text="Agent provider requests require verification.")
    jobs = ProviderJobSnapshot(many=True)


class ProviderCheckConfirmation(ExecutionIdentity):
    workflowStopped = s.BooleanField()
    requestsSettled = s.BooleanField()
    jobsInactive = s.BooleanField()
    jobs = ProviderJobSnapshot(many=True)

    def validate_jobs(self, jobs):
        return ordered_unique(jobs, "stepKey")

    def validate(self, attrs):
        for key in ("workflowStopped", "requestsSettled", "jobsInactive"):
            if self.initial_data.get(key) is not True:
                raise ValidationError({key: "Confirmation requires affirmative evidence."})
        return attrs


class WorkflowError(Object):
    detail = s.CharField()
