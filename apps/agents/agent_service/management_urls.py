from django.shortcuts import get_object_or_404
from django.urls import path
from rest_framework.response import Response

from contracts import agent_management_v1 as schema
from contracts.public_v1 import ListQuery
from studio.api_helpers import consistent_read

from . import configuration as service, registry
from .models import Agent, Skill
from .views import ManagementView


class Models(ManagementView):
    def get(self, request):
        return self.output(schema.AgentModelList, {"items": sorted(registry.models().values(), key=lambda row: row["id"])})


class Agents(ManagementView):
    def get(self, request):
        with consistent_read():
            return self.output(schema.AgentList, service.agents(self.query(ListQuery, request)))

    def post(self, request):
        return self.output(schema.AgentDetail, service.save_agent(None, self.body(schema.AgentCreate, request)), 201)


class AgentDetail(ManagementView):
    def get(self, request, agentId):
        with consistent_read():
            return self.output(schema.AgentDetail, service.agent_detail(get_object_or_404(Agent, pk=agentId)))

    def patch(self, request, agentId):
        return self.output(schema.AgentDetail, service.save_agent(agentId, self.body(schema.AgentUpdate, request)))

    def delete(self, request, agentId):
        service.delete_agent(agentId)
        return Response(status=204)


class AgentState(ManagementView):
    started = False

    def post(self, request, agentId):
        return self.output(schema.AgentDetail, service.set_started(agentId, self.started))


class Skills(ManagementView):
    def get(self, request):
        with consistent_read():
            return self.output(schema.SkillList, service.skills(self.query(ListQuery, request)))

    def post(self, request):
        return self.output(schema.SkillDetail, service.save_skill(None, self.body(schema.SkillCreate, request)), 201)


class SkillDetail(ManagementView):
    def get(self, request, skillId):
        with consistent_read():
            return self.output(schema.SkillDetail, service.skill_detail(get_object_or_404(Skill, pk=skillId)))

    def patch(self, request, skillId):
        return self.output(schema.SkillDetail, service.save_skill(skillId, self.body(schema.SkillUpdate, request)))

    def delete(self, request, skillId):
        service.delete_skill(skillId)
        return Response(status=204)


class Sessions(ManagementView):
    def get(self, request, agentId):
        with consistent_read():
            return self.output(schema.AgentSessionList, service.sessions(agentId, self.query(ListQuery, request)))


class Turns(ManagementView):
    def get(self, request, agentId, sessionId):
        with consistent_read():
            return self.output(schema.AgentTurnList, service.turns(agentId, sessionId, self.query(schema.AgentTurnQuery, request)))


agent = "agents/<uuid:agentId>"
urlpatterns = [
    path("agent-models", Models.as_view()),
    path("agents", Agents.as_view()),
    path(agent, AgentDetail.as_view()),
    path(f"{agent}/start", AgentState.as_view(started=True)),
    path(f"{agent}/stop", AgentState.as_view()),
    path(f"{agent}/sessions", Sessions.as_view()),
    path(f"{agent}/sessions/<uuid:sessionId>/turns", Turns.as_view()),
    path("skills", Skills.as_view()),
    path("skills/<uuid:skillId>", SkillDetail.as_view()),
]
