"""Narrow Agent-to-platform HTTP client."""

from base64 import b64encode
from time import monotonic
from urllib.parse import urlsplit

import httpx
from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from contracts.agent_platform_v1 import MAX_REVIEW_IMAGE_BYTES, MAX_REVIEW_IMAGES_BYTES

from .errors import AgentError
from .transport import exchange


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
            return exchange(method, url, deadline=monotonic() + timeout, max_bytes=2 * 1024 * 1024,
                            headers={"Authorization": f"Bearer {token}"}, **kwargs)
        except (httpx.HTTPError, httpx.InvalidURL, TimeoutError) as exc:
            raise PlatformUnavailable from exc

    def context(self, execution_id, scope, *, timeout=4, reserve=False):
        method = "POST" if reserve else "GET"
        payload = {**scope, "executionId": str(execution_id)} if reserve else scope
        response = self._request(method, execution_id, "agent-context", payload, timeout=timeout)
        if response.status_code == 404:
            raise AgentError(404, "execution_not_found", "Execution is unavailable to this caller.")
        if response.status_code != 200:
            raise PlatformUnavailable
        try:
            payload = response.json()
            deadline = parse_datetime(payload["deadlineAt"])
            refs = payload["inputRefs"]
            if (deadline is None or deadline.utcoffset() is None or type(payload["active"]) is not bool
                    or not isinstance(payload["fixedInput"], dict) or not isinstance(refs, list)
                    or any(not isinstance(ref, dict) or not all(
                        isinstance(ref.get(key), str) for key in ("assetKey", "kind", "versionId")
                    ) for ref in refs)):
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

    def review_images(self, run):
        scope = run.snapshot["scope"]
        execution = run.receipt.execution_id
        sources = [{"uploadId": run.snapshot["fixedInput"]["candidateUploadId"]}]
        sources.extend({"versionId": ref["versionId"]} for ref in run.snapshot["inputRefs"])
        budget = MAX_REVIEW_IMAGES_BYTES
        images = []
        for source in sources:
            image, size = self._read_image(execution, scope, source, min(MAX_REVIEW_IMAGE_BYTES, budget), run.deadline)
            budget -= size
            images.append(image)
        # Full-size views of a composite candidate are extras: skip any that no longer fit the byte budget.
        for item in run.snapshot["fixedInput"].get("imageReviewViewUploads") or ():
            read = self._read_image(execution, scope, {"uploadId": item["uploadId"]},
                                    min(MAX_REVIEW_IMAGE_BYTES, budget), run.deadline, optional=True)
            if read is not None:
                image, size = read
                budget -= size
                images.append(image)
        return images

    def reference_images(self, run):
        budget = MAX_REVIEW_IMAGES_BYTES
        images = []
        for ref in run.snapshot["inputRefs"]:
            if budget <= 0:
                break
            read = self._read_image(run.receipt.execution_id, run.snapshot["scope"], {"versionId": ref["versionId"]},
                                    min(MAX_REVIEW_IMAGE_BYTES, budget), run.deadline, optional=True)
            if read is not None:
                image, size = read
                budget -= size
                images.append(image)
        return images

    def production_media(self, run):
        fixed = run.snapshot["fixedInput"]
        sources = [{"versionId": ref["versionId"]} for ref in run.snapshot["inputRefs"]]
        if handoff := fixed.get("handoffUploadId"):
            sources.insert(0, {"uploadId": handoff})
        execution, scope = run.receipt.execution_id, run.snapshot["scope"]
        images = [
            self._read_image(execution, scope, source, MAX_REVIEW_IMAGE_BYTES, run.deadline)[0]
            for source in sources
        ]
        media = {"inputImages": images}
        if candidate := fixed.get("videoReviewUploadId"):
            media["inputVideo"], _ = self._read_image(
                execution, scope, {"uploadId": candidate}, MAX_REVIEW_IMAGE_BYTES, run.deadline, video=True,
            )
        return media

    def _read_image(self, execution, scope, source, limit, deadline, *, optional=False, video=False):
        def remaining():
            return min(4, (deadline - timezone.now()).total_seconds())

        if remaining() <= 0 or limit <= 0:
            if optional and remaining() > 0:
                return None
            raise PlatformUnavailable
        response = self._request("POST", execution, "agent-input-reads",
                                 {**scope, **source, "executionId": str(execution)}, timeout=remaining())
        if response.status_code != 200:
            raise PlatformUnavailable
        try:
            grant = response.json()
            mime = grant["contentType"]
            size = grant["sizeBytes"]
            expiry = parse_datetime(grant["expiresAt"])
            endpoint = urlsplit(grant["url"])
            if optional and type(grant.get("sizeBytes")) is int and grant["sizeBytes"] > limit:
                return None
            if (grant.get("method") != "GET" or not all(grant.get(k) == v for k, v in source.items())
                    or endpoint.scheme not in ("https", "http") or not endpoint.hostname
                    or endpoint.username or endpoint.password or endpoint.fragment
                    or expiry is None or expiry.utcoffset() is None or not timezone.now() < expiry <= deadline
                    or mime not in (("video/mp4",) if video else ("image/png", "image/jpeg", "image/webp"))
                    or type(size) is not int or not 0 < size <= limit):
                raise ValueError
            result = exchange("GET", grant["url"], deadline=monotonic() + remaining(), max_bytes=size)
            if result.status_code != 200 or len(result.content) != size:
                raise ValueError
            return {**source, "contentType": mime, "base64": b64encode(result.content).decode()}, size
        except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, KeyError, ValueError, TypeError) as exc:
            raise PlatformUnavailable from exc


def job_step(attempt):
    return f"agent:{attempt.key}"
