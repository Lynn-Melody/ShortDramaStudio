"""Platform grants available to the Agent service identity."""

from rest_framework import serializers as s
from rest_framework.exceptions import ValidationError

from .agent_management_v1 import AgentInputRef
from .production_v1 import Object, UUID
from .workflow_v1 import ExecutionIdentity


MAX_REVIEW_IMAGE_BYTES = 8 * 1024 * 1024
MAX_REVIEW_IMAGES_BYTES = MAX_REVIEW_IMAGE_BYTES * 2


class AgentExecutionContext(Object):
    active = s.BooleanField()
    deadlineAt = s.DateTimeField()
    fixedInput = s.DictField()
    inputRefs = AgentInputRef(many=True)


class AgentInputReadRequest(ExecutionIdentity):
    versionId = UUID(required=False)
    uploadId = UUID(required=False)

    def validate(self, data):
        if len(data.keys() & {"versionId", "uploadId"}) != 1:
            raise ValidationError("Specify exactly one input version or current review candidate upload.")
        return data


class AgentInputReadGrant(Object):
    versionId = UUID(required=False)
    uploadId = UUID(required=False)
    method = s.ChoiceField(choices=["GET"])
    url = s.URLField()
    expiresAt = s.DateTimeField()
    contentType = s.CharField()
    sizeBytes = s.IntegerField()
