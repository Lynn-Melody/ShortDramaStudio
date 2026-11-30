from django.urls import path
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from contracts import agent_run_v1 as schema
from contracts.workflow_v1 import ExecutionIdentity, ExecutionScope
from studio.api_helpers import consistent_read

from . import intake, reconcile
from .views import AgentView, RunAuthentication, VerifierAuthentication


ERRORS = {400: OpenApiTypes.OBJECT, 401: schema.AgentRunProblem, 404: schema.AgentRunProblem}
CONFLICTS = {409: schema.AgentRunProblem, 503: schema.AgentRunProblem, **ERRORS}


class RunCollection(AgentView):
    authentication_classes = [RunAuthentication]

    @extend_schema(operation_id="agent_run_create", request=schema.AgentRunRequest,
                   responses={200: schema.AgentRun, 202: schema.AgentRun, 410: schema.AgentRunProblem, **CONFLICTS})
    def post(self, request):
        run, created = intake.accept(self.body(schema.AgentRunRequest, request), request.auth)
        return self.output(schema.AgentRun, intake.present(run), 202 if created else 200)


class RunDetail(AgentView):
    authentication_classes = [RunAuthentication]

    @extend_schema(operation_id="agent_run_read", parameters=[ExecutionScope], responses={200: schema.AgentRun, **ERRORS})
    def get(self, request, runId):
        run = intake.find_run(runId, self.query(ExecutionScope, request), request.auth)
        return self.output(schema.AgentRun, intake.present(run))


class ExecutionEvidence(AgentView):
    authentication_classes = [VerifierAuthentication]

    @extend_schema(operation_id="agent_execution_read", parameters=[ExecutionScope],
                   responses={200: schema.AgentExecutionEvidence, **ERRORS})
    def get(self, request, executionId):
        scope = self.query(ExecutionScope, request)
        with consistent_read():
            return self.output(schema.AgentExecutionEvidence, reconcile.evidence(reconcile.by_scope(executionId, scope)))

    @extend_schema(operation_id="agent_execution_freeze", request=ExecutionIdentity,
                   responses={200: schema.AgentExecutionEvidence, **CONFLICTS})
    def post(self, request, executionId):
        data = self.body(ExecutionIdentity, request)
        if data["executionId"] != str(executionId):
            raise ValidationError({"executionId": ["Must match the path."]})
        scope = intake.scope_for(data)
        reconcile.freeze(executionId, scope)
        with consistent_read():
            return self.output(schema.AgentExecutionEvidence, reconcile.evidence(reconcile.by_scope(executionId, scope)))


class ResolveAttempt(AgentView):
    authentication_classes = [VerifierAuthentication]

    @extend_schema(operation_id="agent_attempt_resolve", request=schema.AgentAttemptResolution,
                   responses={204: None, **CONFLICTS})
    def post(self, request, executionId, attemptId):
        data = self.body(schema.AgentAttemptResolution, request)
        if data["executionId"] != str(executionId):
            raise ValidationError({"executionId": ["Must match the path."]})
        reconcile.resolve(executionId, intake.scope_for(data), attemptId, data["evidence"], data.get("jobId"))
        return Response(status=204)


execution = "internal/v1/agent-executions/<uuid:executionId>"
urlpatterns = [
    path("internal/v1/agent-runs", RunCollection.as_view()),
    path("internal/v1/agent-runs/<uuid:runId>", RunDetail.as_view()),
    path(execution, ExecutionEvidence.as_view()),
    path(f"{execution}/attempts/<uuid:attemptId>/resolve", ResolveAttempt.as_view()),
]
