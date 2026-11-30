from django.conf import settings
from drf_spectacular.extensions import OpenApiAuthenticationExtension
from rest_framework.parsers import JSONParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from contracts.production_v1 import validated
from studio.api_helpers import FieldErrorBodies
from studio.workflow_auth import WorkflowServiceAuthentication


class AgentAuthentication(WorkflowServiceAuthentication):
    token_setting = ""
    identity = ""

    def authenticate(self, request):
        names = ("AGENT_MANAGEMENT_TOKEN", "AGENT_RUN_TOKEN", "AGENT_VERIFIER_TOKEN", "AGENT_PLATFORM_TOKEN")
        token = getattr(settings, self.token_setting)
        if sum(getattr(settings, name) == token for name in names) != 1:
            token = ""
        return self.authenticate_token(request, token, self.identity)


class ManagementAuthentication(AgentAuthentication):
    token_setting = "AGENT_MANAGEMENT_TOKEN"
    identity = "management"


class RunAuthentication(AgentAuthentication):
    token_setting = "AGENT_RUN_TOKEN"
    identity = "workflow"


class VerifierAuthentication(AgentAuthentication):
    token_setting = "AGENT_VERIFIER_TOKEN"
    identity = "verifier"


class RunScheme(OpenApiAuthenticationExtension):
    target_class = RunAuthentication
    name = "agentRunCaller"

    def get_security_definition(self, auto_schema):
        return {"type": "http", "scheme": "bearer"}


class VerifierScheme(RunScheme):
    target_class = VerifierAuthentication
    name = "agentVerifier"


class AgentView(APIView):
    parser_classes = [JSONParser]
    permission_classes = [IsAuthenticated]

    @staticmethod
    def body(serializer, request):
        return validated(serializer, request.data)

    @staticmethod
    def query(serializer, request):
        return validated(serializer, request.query_params)

    @staticmethod
    def output(serializer, data, status=200):
        return Response(serializer(data).data, status=status, headers={"Cache-Control": "no-store"})


class ManagementView(FieldErrorBodies, AgentView):
    authentication_classes = [ManagementAuthentication]
