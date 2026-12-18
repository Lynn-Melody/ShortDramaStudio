import json
import os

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
        "NAME": os.getenv("STUDIO_DB_NAME", "studio"),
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
        "KindEnum": "contracts.public_v1.ASSET_KINDS",
        "ReviewKindEnum": "contracts.public_v1.REVIEW_KINDS",
        "ReviewDecisionEnum": "contracts.public_v1.REVIEW_DECISIONS",
        "ReviewStateEnum": "contracts.public_v1.REVIEW_STATES",
    },
}

WORKFLOW_VERIFIER_TOKEN = os.getenv("STUDIO_WORKFLOW_VERIFIER_TOKEN", "")
STUDIO_S3_ENDPOINT = os.getenv("STUDIO_S3_ENDPOINT", "")
# Browsers fetch signed media reads from this endpoint. It defaults to the API's own S3 endpoint.
STUDIO_S3_BROWSER_ENDPOINT = os.getenv("STUDIO_S3_BROWSER_ENDPOINT", "")
STUDIO_MEDIA_BUCKET = os.getenv("STUDIO_MEDIA_BUCKET", "")
STUDIO_S3_REGION = os.getenv("AWS_DEFAULT_REGION", "us-east-1")
SCHEDULER_MANAGED_WORKFLOW = "studio.agent_workflows.advance_workflow"
SCHEDULER_MANAGED_PREPARE_OUTPUTS = "media.workflow_outputs.prepare_workflow_outputs"

SCHEDULER_TASK_CLASSES = (
    "production.tasks.ShortDrama",
    "production.series_plan_tasks.SeriesPlan",
    "production.series_plan_tasks.SeriesStory",
    "production.series_plan_tasks.SeriesVisualPlan",
    "production.tasks.GlobalAssets",
    "production.tasks.AllEpisodes",
    "production.tasks.MakeEpisode",
    "production.tasks.EpisodeAssets",
    "production.tasks.AllShotImages",
    "production.tasks.AllShots",
    "production.tasks.MakeShot",
    "production.leaves.EpisodeScript",
    "production.leaves.EpisodeBreakdown",
    "production.leaves.CharacterAsset",
    "production.leaves.CharacterVoice",
    "production.leaves.SceneAsset",
    "production.leaves.PropAsset",
    "production.leaves.ShotImage",
    "production.leaves.ShotVideo",
    "production.leaves.EpisodeEdit",
)

AGENT_SERVICE_URL = os.getenv("STUDIO_AGENT_SERVICE_URL", "")
AGENT_MANAGEMENT_TOKEN = os.getenv("STUDIO_AGENT_MANAGEMENT_TOKEN", "")
AGENT_PLATFORM_TOKEN = os.getenv("STUDIO_AGENT_PLATFORM_TOKEN", "")
AGENT_RUN_TOKEN = os.getenv("STUDIO_AGENT_RUN_TOKEN", "")


try:
    EPISODE_MAX_SHOT_DURATION_MS = int(os.getenv("STUDIO_EPISODE_MAX_SHOT_DURATION_MS") or DEFAULT_SHOT_DURATION_LIMIT_MS)
    if not 1 <= EPISODE_MAX_SHOT_DURATION_MS <= DEFAULT_SHOT_DURATION_LIMIT_MS:
        raise ValueError
except ValueError as exc:
    raise ImproperlyConfigured(
        f"STUDIO_EPISODE_MAX_SHOT_DURATION_MS must be an integer from 1 to {DEFAULT_SHOT_DURATION_LIMIT_MS}",
    ) from exc

IMAGE_MEDIA_URL = os.getenv("STUDIO_IMAGE_MEDIA_URL", "")
IMAGE_MEDIA_TOKEN = os.getenv("STUDIO_IMAGE_MEDIA_TOKEN", "")
MINIMAX_API_KEY = os.getenv("STUDIO_MINIMAX_API_KEY", "")
SEEDANCE_API_KEY = os.getenv("STUDIO_SEEDANCE_API_KEY", "")
VIDEO_SELF_CHECK = os.getenv("STUDIO_VIDEO_SELF_CHECK") != "0"
HUMAN_REVIEW = frozenset(node.strip() for node in os.getenv("STUDIO_HUMAN_REVIEW", "").split(",") if node.strip())
if not HUMAN_REVIEW <= {"seriesStory", "characterFront", "aiReviewOverride"}:
    raise ImproperlyConfigured("STUDIO_HUMAN_REVIEW only accepts seriesStory, characterFront and aiReviewOverride")
try:
    REVIEW_REMIND_AFTER_SECONDS = int(os.getenv("STUDIO_REVIEW_REMIND_AFTER") or 7200)
except ValueError as exc:
    raise ImproperlyConfigured("STUDIO_REVIEW_REMIND_AFTER must be a positive number of seconds") from exc
if REVIEW_REMIND_AFTER_SECONDS < 1:
    raise ImproperlyConfigured("STUDIO_REVIEW_REMIND_AFTER must be a positive number of seconds")
SEEDREAM_IMAGES = os.getenv("STUDIO_SEEDREAM_IMAGES") == "1"
SEEDREAM_API_KEY = os.getenv("STUDIO_SEEDREAM_API_KEY", "").strip() or SEEDANCE_API_KEY
SEEDANCE_RESULT_HOSTS = tuple(
    host.strip().lower() for host in os.getenv("STUDIO_SEEDANCE_RESULT_HOSTS", "volces.com").split(",") if host.strip()
)

try:
    IMAGE_FRAME_SIZE = json.loads(os.getenv("STUDIO_IMAGE_FRAME_SIZE") or "null")
except ValueError as exc:
    raise ImproperlyConfigured("STUDIO_IMAGE_FRAME_SIZE must be a JSON resolution") from exc
