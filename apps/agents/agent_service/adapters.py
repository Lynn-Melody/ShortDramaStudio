"""Configurable text adapters. A failed transport never authorizes a second submission."""

import os
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx
from jsonschema import Draft202012Validator
from referencing.exceptions import Unresolvable

from .redact import redact
from .transport import exchange


@dataclass(frozen=True)
class Evidence:
    state: str
    job_id: str = ""
    result: dict | None = None
    usage: dict | None = None


class AdapterUnavailable(Exception):
    """The connection was unavailable before submission."""


class FixedAdapter:
    def __init__(self, model):
        self.model = model

    def submit(self, key, phase, payload, deadline):
        if phase == "summary":
            items = list((payload.get("summary") or {}).get("items", []))
            for turn in payload["history"]:
                items.append({
                    "status": "draft", "text": (turn["reply"] or turn["prompt"])[:200], "sourceTurns": [turn["turnNo"]],
                })
            return Evidence("completed", result={"items": items})
        return Evidence("completed", result=self.model["response"])

    def lookup(self, key, phase, deadline):
        # The fixed adapter never creates a provider job. The original result is unavailable after a crash.
        return Evidence("rejected")


class HttpAdapter:
    def __init__(self, model):
        self.model = model
        prefix = model["connection"]
        self.url = os.getenv(f"{prefix}_URL", "").rstrip("/")
        self.token = os.getenv(f"{prefix}_TOKEN", "")
        try:
            endpoint = urlsplit(self.url)
            valid = (endpoint.scheme in ("http", "https") and endpoint.hostname and not endpoint.username
                     and not endpoint.password and not endpoint.query and not endpoint.fragment and endpoint.port != 0)
        except ValueError:
            valid = False
        if not valid:
            raise AdapterUnavailable

    def submit(self, key, phase, payload, deadline):
        return self._request("POST", "requests", key, deadline, {
            "model": self.model["model"], "phase": phase, "input": payload,
            "maxOutputTokens": self.model["outputLimit"],
        })

    def lookup(self, key, phase, deadline):
        if not self.model["lookup"]:
            return Evidence("unknown")
        return self._request("GET", f"requests/{key}", key, deadline)

    def _request(self, method, resource, key, deadline, data=None):
        headers = {"Idempotency-Key": str(key)}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        try:
            response = exchange(
                method, f"{self.url}/{resource}", json=data, headers=headers, deadline=deadline, max_bytes=1024 * 1024,
            )
            if response.status_code not in (200, 201, 202):
                return Evidence("unknown")
            body = response.json()
            status = body["status"]
            job = body.get("jobId", "")
            result = body.get("result")
            if not isinstance(job, str) or len(job) > 200 or "\x00" in job or redact(job) != job:
                return Evidence("unknown")
            usage_data = body.get("usage")
            usage = {key: value for key, value in usage_data.items()
                     if key in ("inputTokens", "outputTokens") and type(value) is int and value >= 0
                     } if isinstance(usage_data, dict) else {}
            if status == "pending" and job:
                return Evidence("submitted", job, usage=usage)
            if status == "completed":
                return Evidence("completed", job, result if isinstance(result, dict) else None, usage)
            if status == "rejected":
                return Evidence("rejected", job, usage=usage)
            return Evidence("unknown", job)
        except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, KeyError, ValueError, TypeError, AttributeError):
            return Evidence("unknown")


def adapter_for(model):
    return FixedAdapter(model) if model["adapter"] == "fixed" else HttpAdapter(model)


def validated_result(evidence, schema):
    value = redact(evidence.result)
    if not isinstance(value, dict):
        return None
    try:
        return value if Draft202012Validator(schema).is_valid(value) else None
    except (Unresolvable, RecursionError):
        return None
