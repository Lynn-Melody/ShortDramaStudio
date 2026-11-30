from django.db import connection
from django.db.utils import DatabaseError
from django.http import JsonResponse
from django.urls import include, path
from django.views.decorators.http import require_GET

from .run_urls import urlpatterns as runtime


@require_GET
def health(request):
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
    except DatabaseError:
        return JsonResponse({"status": "unavailable"}, status=503)
    return JsonResponse({"status": "ok"})


urlpatterns = [
    path("internal/v1/health", health),
    path("internal/v1/manage/", include("agent_service.management_urls")),
    *runtime,
]
