import os


SECRET_KEY = os.getenv("DJANGO_SECRET_KEY", "local-studio-agent-development-only")
ALLOWED_HOSTS = os.getenv("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1,agents").split(",")
ROOT_URLCONF = "agent_service.urls"
INSTALLED_APPS = ["django.contrib.auth", "django.contrib.contenttypes", "rest_framework", "drf_spectacular", "agent_service"]
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
USE_TZ = True
TIME_ZONE = "UTC"
DATA_UPLOAD_MAX_MEMORY_SIZE = 2 * 1024 * 1024
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.getenv("AGENT_DB_NAME", "studio_agents"),
        "USER": os.getenv("AGENT_DB_USER", "studio_agents"),
        "PASSWORD": os.getenv("AGENT_DB_PASSWORD", "agents-local"),
        "HOST": os.getenv("AGENT_DB_HOST", "127.0.0.1"),
        "PORT": os.getenv("AGENT_DB_PORT", "5432"),
    },
}
REST_FRAMEWORK = {"DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema"}
SPECTACULAR_SETTINGS = {
    "TITLE": "Short Drama Studio Agent Service",
    "VERSION": "1.0.0",
    "OAS_VERSION": "3.1.0",
    "COMPONENT_SPLIT_REQUEST": True,
    "ENUM_NAME_OVERRIDES": {"AgentRunStatusEnum": "contracts.agent_management_v1.RUN_STATES"},
}
AGENT_MANAGEMENT_TOKEN = os.getenv("STUDIO_AGENT_MANAGEMENT_TOKEN", "")
AGENT_RUN_TOKEN = os.getenv("STUDIO_AGENT_RUN_TOKEN", "")
AGENT_VERIFIER_TOKEN = os.getenv("STUDIO_AGENT_VERIFIER_TOKEN", "")
AGENT_PLATFORM_TOKEN = os.getenv("STUDIO_AGENT_PLATFORM_TOKEN", "")
AGENT_PLATFORM_URL = os.getenv("STUDIO_AGENT_PLATFORM_URL", "http://127.0.0.1:8000")
_repair_limit = os.getenv("STUDIO_AGENT_FORMAT_REPAIR", "0")
AGENT_FORMAT_REPAIR = int(_repair_limit) if _repair_limit in ("1", "2", "3") else 0
AGENT_MODEL_REGISTRY = os.getenv("STUDIO_AGENT_MODELS") or "{}"
VIDEO_SELF_CHECK = os.getenv("STUDIO_VIDEO_SELF_CHECK") != "0"


LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "loggers": {"agent_service": {"handlers": ["console"], "level": "INFO", "propagate": False}},
}
