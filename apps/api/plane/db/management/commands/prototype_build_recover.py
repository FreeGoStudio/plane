# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

from django.core.management.base import BaseCommand, CommandError
from plane.db.models import PrototypeBuild
from plane.singularity.prototype_runner import recover_stopped
from plane.singularity.repository_transport import RepositoryError


class Command(BaseCommand):
    help = "Recover one interrupted build only after its recorded worker container has stopped"

    def add_arguments(self, parser):
        parser.add_argument("build_id")

    def handle(self, *args, **options):
        row = PrototypeBuild.objects.get(pk=options["build_id"], status="running")
        try:
            result = recover_stopped(row)
        except RepositoryError as error:
            raise CommandError(error.code) from None
        self.stdout.write(f"{result.pk}: {result.status} ({result.reason})")
