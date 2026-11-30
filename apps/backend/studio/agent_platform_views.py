"""Execution grants for the Agent service. They confer no workflow write access."""

from django.db.models.functions import Now
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework.exceptions import NotFound
from rest_framework.response import Response

from contracts import agent_platform_v1 as schema
from contracts import workflow_v1 as v1
from contracts.production_v1 import validated
from media.models import AssetVersion
from media.storage import sign_preview
from scheduler.models import DispatchKind, Execution, ExecutionState

from .workflow_auth import PlatformAgentAuthentication
from .workflow_views import ERRORS, WorkflowConflict, WorkflowView


def input_refs(fixed):
    pending = [fixed]
    refs = {}
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            if all(isinstance(value.get(key), str) for key in ("versionId", "assetKey", "kind")):
                key = value["versionId"], value["assetKey"], value["kind"]
                refs[key] = dict(zip(("versionId", "assetKey", "kind"), key, strict=True))
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    return [refs[key] for key in sorted(refs)]


class AgentExecutionView(WorkflowView):
    authentication_classes = [PlatformAgentAuthentication]

    def accepted(self, execution_id, scope):
        execution = self.execution(execution_id, scope)
        if not execution.workflow_accepted_at:
            raise NotFound()
        dispatch = get_object_or_404(execution.dispatches, kind=DispatchKind.WORKFLOW)
        return execution, dispatch.payload["input"]

    def active(self, execution):
        return Execution.objects.filter(
            pk=execution.pk, task__current_execution_id=execution.pk, state=ExecutionState.ACCEPTED,
            workflow_accepted_at__isnull=False, deadline_at__gt=Now(),
        ).exists()


class AgentContext(AgentExecutionView):
    @extend_schema(parameters=[v1.ExecutionScope], responses={200: schema.AgentExecutionContext, **ERRORS})
    def get(self, request, executionId):
        scope = validated(v1.ExecutionScope, request.query_params)
        execution, fixed = self.accepted(executionId, scope)
        return Response(schema.AgentExecutionContext({
            "active": self.active(execution), "deadlineAt": execution.deadline_at,
            "fixedInput": fixed, "inputRefs": input_refs(fixed),
        }).data, headers={"Cache-Control": "no-store"})


class AgentInputReads(AgentExecutionView):
    @extend_schema(request=schema.AgentInputReadRequest,
                   responses={200: schema.AgentInputReadGrant, 409: v1.WorkflowError, 503: v1.WorkflowError, **ERRORS})
    def post(self, request, executionId):
        data = validated(schema.AgentInputReadRequest, request.data)
        execution, fixed = self.accepted(executionId, data)
        permitted = [ref for ref in input_refs(fixed) if ref["versionId"] == data["versionId"]]
        if not permitted:
            raise NotFound()
        version = get_object_or_404(
            AssetVersion.objects.select_related("upload", "asset"), pk=data["versionId"],
            asset__project_id=execution.task.schedule_id,
        )
        if not any(ref["assetKey"] == version.asset.asset_key and ref["kind"] == version.asset.kind for ref in permitted):
            raise NotFound()
        if not self.active(execution):
            raise WorkflowConflict("Execution can no longer read fixed inputs.")
        url, expires_at = sign_preview(version.upload, deadline_at=execution.deadline_at)
        if not self.active(execution):
            raise WorkflowConflict("Execution can no longer read fixed inputs.")
        return Response(schema.AgentInputReadGrant({
            "versionId": version.pk, "method": "GET", "url": url, "expiresAt": expires_at,
            "contentType": version.upload.content_type, "sizeBytes": version.upload.size_bytes,
        }).data, headers={"Cache-Control": "no-store"})
