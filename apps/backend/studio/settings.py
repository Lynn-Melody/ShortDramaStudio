import json
import os
from uuid import UUID

from django.core.exceptions import ImproperlyConfigured

from contracts import DEFAULT_SHOT_DURATION_LIMIT_MS

SECRET_KEY = os.getenv("DJANGO_SECRET_KEY", "local-studio-development-only")
DEBUG = os.getenv("DJANGO_DEBUG", "1") == "1"
ALLOWED_HOSTS = os.getenv("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1,api").split(",")
# The development workbench proxies /api from Vite, so its origin differs from the API host.
# Deployments without DEBUG must list their own origins explicitly.
CSRF_TRUSTED_ORIGINS = [
    origin for origin in os.getenv(
        "STUDIO_CSRF_TRUSTED_ORIGINS", "http://127.0.0.1:5173,http://localhost:5173" if DEBUG else "",
    ).split(",") if origin
]
ROOT_URLCONF = "studio.urls"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
USE_TZ = True
TIME_ZONE = "UTC"
STATIC_URL = "/static/"

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "drf_spectacular",
    "scheduler",
    "production",
    "media",
]
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": "studio",
        "USER": "studio",
        "PASSWORD": os.getenv("STUDIO_DB_PASSWORD", "studio-local"),
        "HOST": os.getenv("STUDIO_DB_HOST", "127.0.0.1"),
        "PORT": os.getenv("STUDIO_DB_PORT", "5432"),
        "OPTIONS": {"connect_timeout": 3},
    },
}
REST_FRAMEWORK = {
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
}
SPECTACULAR_SETTINGS = {
    "TITLE": "Short Drama Studio API",
    "VERSION": "1.0.0",
    "OAS_VERSION": "3.1.0",
    "COMPONENT_SPLIT_PATCH": False,
    # Name public enums that share a field name. Internal enum names stay unchanged.
    "ENUM_NAME_OVERRIDES": {
        "TaskStateEnum": "contracts.public_v1.TASK_STATES",
        "ExecutionStateEnum": "contracts.public_v1.EXECUTION_STATES",
        "ProjectStatusEnum": "contracts.public_v1.PROJECT_STATUSES",
        "AssetKindFilterEnum": "contracts.public_v1.KIND_FILTERS",
        "AgentStatusEnum": "contracts.agent_management_v1.AGENT_STATES",
        "AgentRunStatusEnum": "contracts.agent_management_v1.RUN_STATES",
        "AgentSessionStatusEnum": "contracts.agent_management_v1.SESSION_STATES",
        "DocumentKindEnum": "contracts.public_v1.DOCUMENT_KINDS",
    },
}

WORKFLOW_SERVICE_TOKEN = os.getenv("STUDIO_WORKFLOW_SERVICE_TOKEN", "")
WORKFLOW_VERIFIER_TOKEN = os.getenv("STUDIO_WORKFLOW_VERIFIER_TOKEN", "")
STUDIO_S3_ENDPOINT = os.getenv("STUDIO_S3_ENDPOINT", "")
# Browsers fetch signed media reads from this endpoint. It defaults to the API's own S3 endpoint.
STUDIO_S3_BROWSER_ENDPOINT = os.getenv("STUDIO_S3_BROWSER_ENDPOINT", "")
STUDIO_MEDIA_BUCKET = os.getenv("STUDIO_MEDIA_BUCKET", "")
STUDIO_S3_REGION = os.getenv("AWS_DEFAULT_REGION", "us-east-1")
N8N_DISPATCH_TOKEN = os.getenv("STUDIO_N8N_DISPATCH_TOKEN", "")
try:
    N8N_WEBHOOKS = json.loads(os.getenv("STUDIO_N8N_WEBHOOKS") or "{}")
except ValueError as exc:
    raise ImproperlyConfigured("STUDIO_N8N_WEBHOOKS must be a JSON object") from exc
if not isinstance(N8N_WEBHOOKS, dict):
    raise ImproperlyConfigured("STUDIO_N8N_WEBHOOKS must map workflow names to webhook URLs")
SCHEDULER_WORKFLOW_DISPATCHER = "studio.n8n.dispatch_workflow" if N8N_WEBHOOKS else None
SCHEDULER_MANAGED_WORKFLOW = "studio.agent_workflows.advance_workflow"
SCHEDULER_MANAGED_PREPARE_OUTPUTS = "media.workflow_outputs.prepare_workflow_outputs"

SCHEDULER_TASK_CLASSES = (
    "production.tasks.ShortDrama",
    "production.series_plan_tasks.ShortDramaV2",
    "production.series_plan_tasks.SeriesPlanV2",
    "production.series_plan_tasks.SeriesStory",
    "production.series_plan_tasks.SeriesVisualPlan",
    "production.tasks.GlobalAssets",
    "production.tasks.AllEpisodes",
    "production.tasks.MakeEpisode",
    "production.tasks.EpisodeAssets",
    "production.tasks.AllShotImages",
    "production.tasks.AllShots",
    "production.tasks.MakeShot",
    "production.leaves.SeriesPlan",
    "production.leaves.EpisodeScript",
    "production.leaves.EpisodeBreakdown",
    "production.leaves.CharacterAsset",
    "production.leaves.CharacterVoice",
    "production.leaves.SceneAsset",
    "production.leaves.PropAsset",
    "production.leaves.ShotImage",
    "production.leaves.ShotDialogue",
    "production.leaves.ShotVideo",
    "production.leaves.ShotSound",
    "production.leaves.EpisodeEdit",
    "production.leaves.EpisodeEditPlaceholder",
    "production.leaves.NativeRoughCut",
)

AGENT_SERVICE_URL = os.getenv("STUDIO_AGENT_SERVICE_URL", "")
AGENT_MANAGEMENT_TOKEN = os.getenv("STUDIO_AGENT_MANAGEMENT_TOKEN", "")
AGENT_PLATFORM_TOKEN = os.getenv("STUDIO_AGENT_PLATFORM_TOKEN", "")
AGENT_RUN_TOKEN = os.getenv("STUDIO_AGENT_RUN_TOKEN", "")


def _agent_bindings(setting, roles, *, optional=()):
    try:
        bindings = json.loads(os.getenv(setting) or "{}")
        if not isinstance(bindings, dict) or (
            bindings and not set(roles) <= bindings.keys() <= set((*roles, *optional))
        ):
            raise ValueError
        return {name: str(UUID(agent)) for name, agent in bindings.items()}
    except (ValueError, TypeError, AttributeError) as exc:
        raise ImproperlyConfigured(f"{setting} must provide Agent UUIDs for {', '.join(roles)}") from exc


SERIES_PLAN_AGENTS = _agent_bindings("STUDIO_SERIES_PLAN_AGENTS", ("writer", "reviewer", "artDirector"))
EPISODE_SCRIPT_AGENTS = _agent_bindings("STUDIO_EPISODE_SCRIPT_AGENTS", ("writer", "reviewer"))
EPISODE_BREAKDOWN_AGENTS = _agent_bindings("STUDIO_EPISODE_BREAKDOWN_AGENTS", ("director",))
SHOT_IMAGE_AGENTS = _agent_bindings("STUDIO_SHOT_IMAGE_AGENTS", ("director",))
ASSET_PROMPT_AGENTS = _agent_bindings("STUDIO_ASSET_PROMPT_AGENTS", ("reviewer",), optional=("writer",))

try:
    EPISODE_MAX_SHOT_DURATION_MS = int(os.getenv("STUDIO_EPISODE_MAX_SHOT_DURATION_MS") or DEFAULT_SHOT_DURATION_LIMIT_MS)
    if not 1 <= EPISODE_MAX_SHOT_DURATION_MS <= DEFAULT_SHOT_DURATION_LIMIT_MS:
        raise ValueError
except ValueError as exc:
    raise ImproperlyConfigured(
        f"STUDIO_EPISODE_MAX_SHOT_DURATION_MS must be an integer from 1 to {DEFAULT_SHOT_DURATION_LIMIT_MS}",
    ) from exc

try:
    GLOBAL_IMAGE_REVIEWER = str(UUID(reviewer)) if (reviewer := os.getenv("STUDIO_GLOBAL_IMAGE_REVIEWER")) else ""
except ValueError as exc:
    raise ImproperlyConfigured("STUDIO_GLOBAL_IMAGE_REVIEWER must be an Agent UUID") from exc
VIDEO_PRODUCTION = _agent_bindings("STUDIO_VIDEO_PRODUCTION", ("producer",))
IMAGE_PRODUCTION = os.getenv("STUDIO_IMAGE_PRODUCTION", "")
IMAGE_MEDIA_URL = os.getenv("STUDIO_IMAGE_MEDIA_URL", "")
IMAGE_MEDIA_TOKEN = os.getenv("STUDIO_IMAGE_MEDIA_TOKEN", "")
CHARACTER_VOICES = os.getenv("STUDIO_CHARACTER_VOICES") == "1"
MINIMAX_API_KEY = os.getenv("STUDIO_MINIMAX_API_KEY", "")
NATIVE_VIDEO_MODEL = os.getenv("STUDIO_NATIVE_VIDEO_MODEL", "").strip()
SEEDANCE_API_KEY = os.getenv("STUDIO_SEEDANCE_API_KEY", "")
SEEDREAM_IMAGES = os.getenv("STUDIO_SEEDREAM_IMAGES") == "1"
SEEDREAM_API_KEY = os.getenv("STUDIO_SEEDREAM_API_KEY", "").strip() or SEEDANCE_API_KEY
SEEDANCE_RESULT_HOSTS = tuple(
    host.strip().lower() for host in os.getenv("STUDIO_SEEDANCE_RESULT_HOSTS", "volces.com").split(",") if host.strip()
)
