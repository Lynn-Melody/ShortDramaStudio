"""Public workbench contract for fixed positions and read-only history."""

from drf_spectacular.utils import extend_schema_serializer
from rest_framework import serializers as s

from .production_v1 import Object
from .public_v1 import ListQuery


POSITIONS = {
    "screenwriter": "编剧", "script_reviewer": "剧本审核", "art_director": "美术总监",
    "director": "导演", "storyboard_director": "分镜导演", "image_producer": "图片制作",
    "video_producer": "视频制作", "sound_director": "配音音效", "quality_reviewer": "质量审核",
}

AGENT_STATES = ("stopped", "started")
RUN_STATES = ("queued", "running", "reconciling", "succeeded", "failed", "expired")
SESSION_STATES = ("processing", "succeeded", "failed", "expired")


class AgentModel(s.Serializer):
    id = s.CharField(max_length=100)
    name = s.CharField(max_length=200)


class AgentModelList(s.Serializer):
    items = AgentModel(many=True)


class AgentSummary(s.Serializer):
    id = s.UUIDField()
    name = s.CharField(max_length=200)
    role = s.ChoiceField(choices=tuple(POSITIONS))
    description = s.CharField()
    implemented = s.BooleanField()
    modelId = s.CharField(max_length=100, allow_blank=True)
    modelName = s.CharField(max_length=200, allow_blank=True)
    status = s.ChoiceField(choices=AGENT_STATES)
    configVersion = s.IntegerField(min_value=1)


class AgentDetail(AgentSummary):
    pass


class AgentList(s.Serializer):
    items = AgentSummary(many=True)
    nextCursor = s.CharField(allow_null=True)


@extend_schema_serializer(component_name="PatchedAgentUpdate")
class AgentUpdate(Object):
    configVersion = s.IntegerField(min_value=1)
    modelId = s.CharField(max_length=100)


class AgentSession(s.Serializer):
    id = s.UUIDField()
    name = s.CharField(max_length=200)
    lastActivityAt = s.DateTimeField()
    status = s.ChoiceField(choices=SESSION_STATES)


class AgentSessionList(s.Serializer):
    items = AgentSession(many=True)
    nextCursor = s.CharField(allow_null=True)


class AgentTurnQuery(ListQuery):
    cursor = s.CharField(max_length=1024, required=False, help_text="Load turns older than this page.")
    afterTurn = s.IntegerField(min_value=0, max_value=2147483647, required=False,
                               help_text="Load turns after this number in ascending order.")
    fromTurn = s.IntegerField(min_value=1, max_value=2147483647, required=False,
                              help_text="Refresh this turn and load following turns in ascending order.")

    def validate(self, attrs):
        if sum(key in attrs for key in ("cursor", "afterTurn", "fromTurn")) > 1:
            raise s.ValidationError("Use one of cursor, afterTurn or fromTurn.")
        return attrs


class AgentManagementError(s.Serializer):
    detail = s.CharField()
    code = s.CharField(required=False)


class AgentTurnError(s.Serializer):
    code = s.CharField()
    detail = s.CharField()


class AgentInputRef(s.Serializer):
    assetKey = s.CharField(max_length=200)
    kind = s.CharField(max_length=50)
    versionId = s.UUIDField()


class AgentTurn(s.Serializer):
    id = s.UUIDField()
    runId = s.UUIDField()
    turnNo = s.IntegerField(min_value=1)
    status = s.ChoiceField(choices=RUN_STATES)
    prompt = s.CharField()
    reply = s.CharField(allow_null=True)
    error = AgentTurnError(allow_null=True)
    inputRefs = AgentInputRef(many=True)
    createdAt = s.DateTimeField()
    finishedAt = s.DateTimeField(allow_null=True)


class AgentTurnList(s.Serializer):
    items = AgentTurn(many=True)
    nextCursor = s.CharField(allow_null=True)
    hasMoreAfter = s.BooleanField()
