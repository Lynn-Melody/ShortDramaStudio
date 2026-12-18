import os
import time
from uuid import UUID

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections

from production.agent_job_verification import candidates, verify


class Command(BaseCommand):
    help = "Preview failed executions with completed Agent jobs. Use --apply to confirm inactive jobs."

    def add_arguments(self, parser):
        parser.add_argument("--project", type=UUID)
        parser.add_argument("--execution", type=UUID)
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--watch", action="store_true")
        parser.add_argument("--interval", type=int, default=60, help="Seconds between scans (default 60).")

    def handle(self, *args, **options):
        token = os.getenv("STUDIO_AGENT_VERIFIER_TOKEN", "")
        if not settings.AGENT_SERVICE_URL or not token:
            raise CommandError("Configure STUDIO_AGENT_SERVICE_URL and STUDIO_AGENT_VERIFIER_TOKEN.")
        if options["interval"] <= 0:
            raise CommandError("--interval must be positive.")
        while True:
            for row in candidates(options["project"], options["execution"]).iterator(chunk_size=100):
                status = verify(row, apply=options["apply"], token=token)
                self.stdout.write(f"{row.pk} {status}")
            if not options["watch"]:
                return
            close_old_connections()
            time.sleep(options["interval"])
