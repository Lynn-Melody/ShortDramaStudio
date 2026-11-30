"""Narrow Agent-to-platform HTTP client."""

import httpx
from django.conf import settings
from django.utils.dateparse import parse_datetime

from .errors import AgentError


class PlatformUnavailable(Exception):
    pass


class PlatformClient:
    def _request(self, method, execution_id, resource, payload, *, timeout=4):
        token = settings.AGENT_PLATFORM_TOKEN
        if not token:
            raise PlatformUnavailable
        url = f"{settings.AGENT_PLATFORM_URL.rstrip('/')}/internal/v1/executions/{execution_id}/{resource}"
        kwargs = {"params": payload} if method == "GET" else {"json": payload}
        try:
            return httpx.request(method, url, timeout=timeout, trust_env=False,
                                 headers={"Authorization": f"Bearer {token}"}, **kwargs)
        except httpx.HTTPError as exc:
            raise PlatformUnavailable from exc

    def context(self, execution_id, scope, *, timeout=4):
        response = self._request("GET", execution_id, "agent-context", scope, timeout=timeout)
        if response.status_code == 404:
            raise AgentError(404, "execution_not_found", "Execution is unavailable to this caller.")
        if response.status_code != 200:
            raise PlatformUnavailable
        try:
            payload = response.json()
            deadline = parse_datetime(payload["deadlineAt"])
            if (deadline is None or deadline.utcoffset() is None or type(payload["active"]) is not bool
                    or not isinstance(payload["fixedInput"], dict) or not isinstance(payload["inputRefs"], list)):
                raise ValueError
            return {**payload, "deadlineAt": deadline}
        except (KeyError, ValueError, TypeError, AttributeError) as exc:
            raise PlatformUnavailable from exc

    def register(self, attempt, *, timeout=4):
        run = attempt.run
        scope = run.snapshot["scope"]
        response = self._request("PUT", run.receipt.execution_id, f"provider-jobs/{job_step(attempt)}", {
            **scope, "executionId": str(run.receipt.execution_id), "provider": run.snapshot["model"]["provider"],
            "jobId": attempt.job_id,
        }, timeout=timeout)
        if response.status_code == 204:
            return ""
        if response.status_code in (400, 404, 409):
            return "platform_registration_conflict"
        raise PlatformUnavailable


def job_step(attempt):
    return f"agent:{attempt.key}"
