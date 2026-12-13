from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError
from rest_framework.parsers import JSONParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from contracts import workflow_v1 as v1
from contracts.production_v1 import validated
from scheduler.models import Execution
from scheduler.service import PROVIDER_CHECK, StateConflict
from scheduler.worker import configured_scheduler

from .workflow_auth import PlatformAgentAuthentication, WorkflowVerifierAuthentication


class WorkflowConflict(APIException):
    status_code = 409


ERRORS = {400: OpenApiTypes.OBJECT, 401: v1.WorkflowError, 404: v1.WorkflowError}


class WorkflowView(APIView):
    authentication_classes = [PlatformAgentAuthentication]
    parser_classes = [JSONParser]
    permission_classes = [IsAuthenticated]

    def execution(self, execution_id, scope):
        if "executionId" in scope and scope["executionId"] != str(execution_id):
            raise ValidationError({"executionId": "Must match the path execution ID."})
        return get_object_or_404(
            Execution.objects.select_related("task"),
            pk=execution_id,
            task_id=scope["taskId"],
            task__schedule_id=scope["projectId"],
            task__definition_version=scope["schemaVersion"],
        )


class RegisterProviderJob(WorkflowView):
    @extend_schema(
        request=v1.ProviderJobRegistration, responses={204: None, 403: v1.WorkflowError, 409: v1.WorkflowError, **ERRORS},
    )
    def put(self, request, executionId, stepKey):
        data = validated(v1.ProviderJobRegistration, request.data)
        execution = self.execution(executionId, data)
        if not stepKey.startswith("agent:"):
            raise PermissionDenied("Step key belongs to a different service identity.")
        # The URL converter limits characters and length to the wire identifier grammar.
        try:
            configured_scheduler().register_provider_job(
                execution.id, stepKey, data["provider"], data["jobId"], allow_failed_reconciliation=True,
            )
        except StateConflict as exc:
            raise WorkflowConflict(str(exc)) from exc
        return Response(status=204)


class ProviderCheck(WorkflowView):
    authentication_classes = [WorkflowVerifierAuthentication]

    @extend_schema(parameters=[v1.ExecutionScope], responses={200: v1.ProviderCheckSnapshot, **ERRORS})
    def get(self, request, executionId):
        scope = validated(v1.ExecutionScope, request.query_params)
        execution = self.execution(executionId, scope)
        return Response({
            "pending": (
                execution.task.current_execution_id == execution.id and execution.task.blocked_reason == PROVIDER_CHECK
            ),
            **({"agentRequestsReserved": True} if execution.provider_requests_reserved else {}),
            "jobs": [
                {"stepKey": key, "provider": job["provider"], "jobId": job["job_id"]}
                for key, job in sorted(execution.provider_jobs.items())
            ],
        })

    @extend_schema(request=v1.ProviderCheckConfirmation, responses={204: None, 409: v1.WorkflowError, **ERRORS})
    def post(self, request, executionId):
        data = validated(v1.ProviderCheckConfirmation, request.data)
        execution = self.execution(executionId, data)
        jobs = {job["stepKey"]: {"provider": job["provider"], "job_id": job["jobId"]} for job in data["jobs"]}
        try:
            configured_scheduler().confirm_provider_jobs_inactive(execution.id, jobs=jobs)
        except StateConflict as exc:
            raise WorkflowConflict(str(exc)) from exc
        return Response(status=204)
