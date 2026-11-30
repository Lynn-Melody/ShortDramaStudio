"""Platform grants available to the Agent service identity."""

from rest_framework import serializers as s

from .agent_management_v1 import AgentInputRef
from .production_v1 import Object, UUID
from .workflow_v1 import ExecutionIdentity


class AgentExecutionContext(Object):
    active = s.BooleanField()
    deadlineAt = s.DateTimeField()
    fixedInput = s.DictField()
    inputRefs = AgentInputRef(many=True)


class AgentInputReadRequest(ExecutionIdentity):
    versionId = UUID()


class AgentInputReadGrant(Object):
    versionId = UUID()
    method = s.ChoiceField(choices=["GET"])
    url = s.URLField()
    expiresAt = s.DateTimeField()
    contentType = s.CharField()
    sizeBytes = s.IntegerField()
