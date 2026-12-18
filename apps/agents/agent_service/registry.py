"""Deployment-owned model definitions and position capabilities."""

import json
import re

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

IDENTIFIER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,99}\Z")
ENV_NAME = re.compile(r"[A-Z][A-Z0-9_]{0,99}\Z")


def _object(value, variable):
    try:
        parsed = json.loads(value) if isinstance(value, str) else value
        if not isinstance(parsed, dict):
            raise ValueError
        return parsed
    except ValueError as exc:
        raise ImproperlyConfigured(f"{variable} must be a JSON object.") from exc


def _text(value, limit):
    return isinstance(value, str) and 0 < len(value.strip()) <= limit and value == value.strip()


def _integer(value, low, high):
    return type(value) is int and low <= value <= high


def models():
    entries = _object(settings.AGENT_MODEL_REGISTRY, "STUDIO_AGENT_MODELS")
    limits = {}
    result = {}
    for key, value in entries.items():
        if not isinstance(value, dict) or not IDENTIFIER.fullmatch(key):
            raise ImproperlyConfigured("Invalid Agent model entry.")
        model = {
            "id": key, "name": value.get("name"), "adapter": value.get("adapter"),
            "pool": value.get("pool"), "provider": value.get("provider"),
            "model": value.get("model", key), "parallelism": value.get("parallelism", 1),
            "contextLimit": value.get("contextLimit", 32768), "outputLimit": value.get("outputLimit", 4096),
            "timeoutSeconds": value.get("timeoutSeconds", 60), "capabilities": value.get("capabilities", ["text"]),
        }
        if (not _text(model["name"], 200) or not _text(model["model"], 200)
                or not isinstance(model["pool"], str) or not IDENTIFIER.fullmatch(model["pool"])
                or not isinstance(model["provider"], str) or not IDENTIFIER.fullmatch(model["provider"])
                or not _integer(model["parallelism"], 1, 100)
                or not _integer(model["contextLimit"], 128, 2_000_000)
                or not _integer(model["outputLimit"], 1, model["contextLimit"] - 1)
                or not _integer(model["timeoutSeconds"], 1, 300)
                or model["capabilities"] not in (["text"], ["text", "image"], ["text", "image", "video"])):
            raise ImproperlyConfigured(f"Invalid parameters for Agent model {key}.")
        if model["adapter"] == "fixed":
            response = value.get("response")
            if not isinstance(response, dict):
                raise ImproperlyConfigured(f"Fixed Agent model {key} requires an object response.")
            model["response"] = response
        elif model["adapter"] == "http":
            connection = value.get("connection")
            if not isinstance(connection, str) or not ENV_NAME.fullmatch(connection):
                raise ImproperlyConfigured(f"HTTP Agent model {key} requires a connection prefix.")
            model["connection"] = connection
            model["lookup"] = value.get("lookup", False)
            if type(model["lookup"]) is not bool:
                raise ImproperlyConfigured(f"Invalid lookup setting for Agent model {key}.")
        else:
            raise ImproperlyConfigured(f"Unknown adapter for Agent model {key}.")
        pool = f"{model['provider']}:{model['pool']}"
        if limits.setdefault(pool, model["parallelism"]) != model["parallelism"]:
            raise ImproperlyConfigured(f"Parallelism must agree across Agent pool {pool}.")
        model["pool"] = pool
        result[key] = model
    return result


def required_media(role, *, video_self_check=None):
    if role == "video_producer":
        if video_self_check is None:
            video_self_check = settings.VIDEO_SELF_CHECK
        return "video" if video_self_check else "image"
    return "image" if role in ("image_producer", "quality_reviewer") else "text"


def supports(role, model, *, video_self_check=None):
    media = required_media(role, video_self_check=video_self_check)
    return model is not None and media in model["capabilities"]


def restrict_image_review_views(schema, views):
    issue = {"properties": {"view": {"enum": views}}}
    restriction = {"properties": {"issues": {"items": issue}}}
    return {**schema, "allOf": [*schema.get("allOf", []), restriction]}
