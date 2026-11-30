"""Authenticated workbench gateway to the Agent service."""

import httpx
from django.conf import settings
from drf_spectacular.utils import extend_schema
from rest_framework.response import Response

from contracts import agent_management_v1 as agent
from contracts import public_v1 as v1
from contracts.production_v1 import validated

from .workbench_views import CSRF, NO_STORE, WorkbenchView


READ_ERRORS = {403: agent.AgentManagementError, 404: agent.AgentManagementError, 503: agent.AgentManagementError}
WRITE_ERRORS = {400: v1.FieldErrors, 409: agent.AgentManagementError, **READ_ERRORS}


class AgentManagementView(WorkbenchView):
    def forward(self, method, resource, *, query=None, body=None, success=200):
        unavailable = Response(
            {"code": "agent_service_unavailable", "detail": "Agent service unavailable."}, status=503, headers=NO_STORE,
        )
        url = settings.AGENT_SERVICE_URL
        token = settings.AGENT_MANAGEMENT_TOKEN
        if not url or not token:
            return unavailable
        try:
            response = httpx.request(
                method, f"{url.rstrip('/')}/internal/v1/manage/{resource}",
                params=query, json=body, headers={"Authorization": f"Bearer {token}"},
                timeout=5, trust_env=False,
            )
            if response.status_code == success:
                return Response(None if success == 204 else response.json(), status=success, headers=NO_STORE)
            if response.status_code in (400, 404, 409):
                return Response(response.json(), status=response.status_code, headers=NO_STORE)
        except (httpx.HTTPError, ValueError):
            return unavailable
        return unavailable

    def list_resource(self, request, resource, serializer=v1.ListQuery):
        return self.forward("GET", resource, query=validated(serializer, request.query_params))

    def write_resource(self, request, resource, serializer, success=200):
        validated(serializer, request.data)
        return self.forward(request.method, resource, body=request.data, success=success)


class AgentsView(AgentManagementView):
    @extend_schema(operation_id="agents_list", parameters=[v1.ListQuery],
                   responses={200: agent.AgentList, 400: v1.FieldErrors, **READ_ERRORS})
    def get(self, request):
        return self.list_resource(request, "agents")

    @extend_schema(operation_id="agents_create", parameters=CSRF, request=agent.AgentCreate,
                   responses={201: agent.AgentDetail, **WRITE_ERRORS})
    def post(self, request):
        return self.write_resource(request, "agents", agent.AgentCreate, success=201)


class AgentView(AgentManagementView):
    @extend_schema(operation_id="agent_read", responses={200: agent.AgentDetail, **READ_ERRORS})
    def get(self, request, agentId):
        return self.forward("GET", f"agents/{agentId}")

    @extend_schema(operation_id="agent_update", parameters=CSRF, request=agent.AgentUpdate,
                   responses={200: agent.AgentDetail, **WRITE_ERRORS})
    def patch(self, request, agentId):
        return self.write_resource(request, f"agents/{agentId}", agent.AgentUpdate)

    @extend_schema(operation_id="agent_delete", parameters=CSRF, responses={204: None, 409: agent.AgentManagementError, **READ_ERRORS})
    def delete(self, request, agentId):
        return self.forward("DELETE", f"agents/{agentId}", success=204)


class StartAgent(AgentManagementView):
    @extend_schema(operation_id="agent_start", parameters=CSRF, request=None,
                   responses={200: agent.AgentDetail, **READ_ERRORS})
    def post(self, request, agentId):
        return self.forward("POST", f"agents/{agentId}/start")


class StopAgent(AgentManagementView):
    @extend_schema(operation_id="agent_stop", parameters=CSRF, request=None,
                   responses={200: agent.AgentDetail, **READ_ERRORS})
    def post(self, request, agentId):
        return self.forward("POST", f"agents/{agentId}/stop")


class AgentModelsView(AgentManagementView):
    @extend_schema(operation_id="agent_models_list", responses={200: agent.AgentModelList, **READ_ERRORS})
    def get(self, request):
        return self.forward("GET", "agent-models")


class SkillsView(AgentManagementView):
    @extend_schema(operation_id="skills_list", parameters=[v1.ListQuery],
                   responses={200: agent.SkillList, 400: v1.FieldErrors, **READ_ERRORS})
    def get(self, request):
        return self.list_resource(request, "skills")

    @extend_schema(operation_id="skills_create", parameters=CSRF, request=agent.SkillCreate,
                   responses={201: agent.SkillDetail, **WRITE_ERRORS})
    def post(self, request):
        return self.write_resource(request, "skills", agent.SkillCreate, success=201)


class SkillView(AgentManagementView):
    @extend_schema(operation_id="skill_read", responses={200: agent.SkillDetail, **READ_ERRORS})
    def get(self, request, skillId):
        return self.forward("GET", f"skills/{skillId}")

    @extend_schema(operation_id="skill_update", parameters=CSRF, request=agent.SkillUpdate,
                   responses={200: agent.SkillDetail, **WRITE_ERRORS})
    def patch(self, request, skillId):
        return self.write_resource(request, f"skills/{skillId}", agent.SkillUpdate)

    @extend_schema(operation_id="skill_delete", parameters=CSRF, responses={204: None, 409: agent.AgentManagementError, **READ_ERRORS})
    def delete(self, request, skillId):
        return self.forward("DELETE", f"skills/{skillId}", success=204)


class AgentSessionsView(AgentManagementView):
    @extend_schema(operation_id="agent_sessions_list", parameters=[v1.ListQuery],
                   responses={200: agent.AgentSessionList, 400: v1.FieldErrors, **READ_ERRORS})
    def get(self, request, agentId):
        return self.list_resource(request, f"agents/{agentId}/sessions")


class AgentTurnsView(AgentManagementView):
    @extend_schema(operation_id="agent_turns_list", parameters=[agent.AgentTurnQuery],
                   responses={200: agent.AgentTurnList, 400: v1.FieldErrors, **READ_ERRORS})
    def get(self, request, agentId, sessionId):
        return self.list_resource(request, f"agents/{agentId}/sessions/{sessionId}/turns", agent.AgentTurnQuery)
