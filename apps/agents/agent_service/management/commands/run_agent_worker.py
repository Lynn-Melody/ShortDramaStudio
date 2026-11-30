import logging
import signal
from concurrent.futures import ThreadPoolExecutor
from threading import Event

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError, close_old_connections, connections

from ...worker import Worker, expire_receipts


log = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Run the Agent queue and provider registration outbox."

    def add_arguments(self, parser):
        parser.add_argument("--concurrency", type=int, default=4)

    def handle(self, *args, **options):
        concurrency = options["concurrency"]
        if concurrency < 1:
            raise CommandError("--concurrency must be positive.")
        stopped = Event()
        for signum in (signal.SIGINT, signal.SIGTERM):
            signal.signal(signum, lambda *_: stopped.set())

        def loop(index):
            worker = Worker()
            idle = 0
            try:
                while not stopped.is_set():
                    close_old_connections()
                    try:
                        if index == 0 and idle % 300 == 0:
                            expire_receipts()
                        worked = worker.tick()
                    except DatabaseError:
                        log.exception("agent_worker_database_error")
                        worked = False
                    if not worked:
                        idle += 1
                        stopped.wait(1)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            futures = [executor.submit(loop, index) for index in range(concurrency)]
            while not stopped.wait(1):
                for future in futures:
                    if future.done():
                        stopped.set()
                        future.result()
