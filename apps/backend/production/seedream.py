"""Generate a single image through the Beijing Ark endpoint."""

import json
import logging
from base64 import b64decode

import httpx
from django.conf import settings
from django.utils import timezone

from contracts.agent_platform_v1 import MAX_REVIEW_IMAGE_BYTES
from scheduler.worker import DeliveryError


SEEDREAM_URL = "https://ark.cn-beijing.volces.com/api/v3/images/generations"
SEEDREAM_MODEL = "doubao-seedream-5-5-261028"
SEEDREAM_CONTENT_TYPE = "image/jpeg"
SEEDREAM_MAX_REFERENCES = 10
SEEDREAM_READ_TIMEOUT_SECONDS = 90
MAX_RESPONSE_BYTES = 4 * ((MAX_REVIEW_IMAGE_BYTES + 2) // 3) + 64 * 1024
# Seedream 5.5 accepts "WxH" with 921600–8294400 total pixels and a 1/16–16 aspect ratio.
# Full-body character views are portrait, so the figure and its small details use the whole frame.
# Other views keep the 2K tier and take their shape from the prompt.
PORTRAIT_SIZE = "1584x2816"
SEEDREAM_SIZES = {"front": PORTRAIT_SIZE, "side": PORTRAIT_SIZE, "back": PORTRAIT_SIZE}
logger = logging.getLogger(__name__)


def seedream_prompt(fixed, plan):
    prompt = []
    if asset := fixed.get("asset"):
        prompt.append(f"素材：{asset['title']}\n设计要求：{asset['description']}")
    if visual_guide := fixed.get("visualGuide"):
        prompt.append(f"全剧视觉风格：{visual_guide}")
    prompt.append(plan["instructions"])
    return "\n\n".join(prompt)


def seedream_image(deadline_at, fixed, plan, *, request_id):
    body = {
        "model": SEEDREAM_MODEL,
        "prompt": seedream_prompt(fixed, plan),
        "size": SEEDREAM_SIZES.get(plan.get("view"), "2K"),
        "output_format": "jpeg",
        "background": "opaque",
        "response_format": "b64_json",
        "watermark": False,
    }
    if references := plan["references"]:
        body["image"] = [f"data:{ref['contentType']};base64,{ref['base64']}" for ref in references]

    remaining = (deadline_at - timezone.now()).total_seconds()
    if remaining <= 0:
        raise DeliveryError("image_media_deadline_elapsed", retryable=False)
    headers = {
        "Authorization": f"Bearer {settings.SEEDREAM_API_KEY}",
        "Accept-Encoding": "identity",
        "X-Client-Request-Id": request_id,
    }
    timeout = httpx.Timeout(min(SEEDREAM_READ_TIMEOUT_SECONDS, remaining), connect=min(5, remaining))
    try:
        # The caller holds the execution lock and can recover an uploaded view after its lease expires.
        with httpx.stream("POST", SEEDREAM_URL, json=body, headers=headers, trust_env=False,
                          timeout=timeout) as response:
            if response.status_code != 200:
                raise DeliveryError(f"seedream_http_{response.status_code}", retryable=False)
            payload = bytearray()
            for chunk in response.iter_bytes():
                if len(payload) + len(chunk) > MAX_RESPONSE_BYTES:
                    raise DeliveryError("seedream_image_too_large", retryable=False)
                payload.extend(chunk)
    except httpx.HTTPError as exc:
        logger.warning("Seedream request %s did not complete (%s)", request_id, type(exc).__name__)
        raise DeliveryError("seedream_submit_unknown", retryable=False) from exc

    try:
        result = json.loads(payload)
        [item] = result["data"]
        raw = b64decode(item["b64_json"], validate=True)
    except (KeyError, TypeError, ValueError) as exc:
        raise DeliveryError("seedream_invalid_response", retryable=False) from exc
    if not 0 < len(raw) <= MAX_REVIEW_IMAGE_BYTES:
        raise DeliveryError("seedream_invalid_response", retryable=False)
    return raw
