# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

import logging
import os
import threading
from datetime import timedelta
from django.core.management.base import BaseCommand
from django.db import close_old_connections
from hatchet_sdk import Hatchet
from plane.db.models import PrototypeBuild
from plane.singularity.prototype_runner import execute_next

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Dispatch durable prototype build intents to Hatchet; one global executing claim"

    def handle(self, *args, **options):
        hatchet = Hatchet()

        @hatchet.task(
            name="plane-prototype-build",
            execution_timeout=timedelta(seconds=int(os.environ.get("PROTOTYPE_BUILD_TIMEOUT_SECONDS", "1500")) + 300),
            schedule_timeout=timedelta(minutes=5),
            retries=0,
        )
        def build(input, ctx):
            close_old_connections()
            try:
                return execute_next(ctx.workflow_run_id)
            finally:
                close_old_connections()

        stop = threading.Event()

        def dispatch():
            # Scan persisted build intents only, never scan Git branches or create
            # compensating builds. Lost Hatchet acknowledgements are harmless:
            # duplicate wakeups must pass the existing DB execution mutex.
            while not stop.wait(5):
                try:
                    close_old_connections()
                    if (
                        PrototypeBuild.objects.filter(status="queued").exists()
                        and not PrototypeBuild.objects.filter(status="running").exists()
                    ):
                        build.run({}, wait_for_result=False)
                except Exception:
                    logger.warning("Prototype dispatch unavailable; durable intents retained")
                finally:
                    close_old_connections()

        def receive():
            from plane.singularity.prototype_push import process_next

            while not stop.is_set():
                close_old_connections()
                try:
                    if not process_next():
                        stop.wait(2)
                except Exception as exc:
                    logger.warning("Prototype push deferred (%s)", type(exc).__name__)
                    stop.wait(5)
                finally:
                    close_old_connections()

        threading.Thread(target=receive, daemon=True).start()
        threading.Thread(target=dispatch, daemon=True).start()
        try:
            hatchet.worker("plane-prototype-worker", slots=1, workflows=[build]).start()
        finally:
            stop.set()
