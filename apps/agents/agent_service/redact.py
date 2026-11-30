"""Keep signed grants and explicit credentials out of persisted conversations."""

import re


SIGNED_URL = re.compile(r"https?://[^\s<>\"']*(?:x-amz-signature|x-goog-signature|[?&]sig)=\S+", re.IGNORECASE)
BEARER = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]+", re.IGNORECASE)
SECRET_KEYS = {"authorization", "apikey", "api_key", "password", "access_token", "secret", "secret_key"}


def redact(value):
    if isinstance(value, str):
        return BEARER.sub("Bearer [redacted]", SIGNED_URL.sub("[redacted signed URL]", value.replace("\x00", "�")))
    if isinstance(value, dict):
        return {key.replace("\x00", "�"): "[redacted]" if key.lower() in SECRET_KEYS else redact(item) for key, item in value.items()}
    if isinstance(value, list):
        return [redact(item) for item in value]
    return value
