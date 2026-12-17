# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

"""Read-only project and work item views of registered documents and published previews."""

from urllib.parse import quote

from django.conf import settings
from rest_framework.response import Response

from plane.db.models import Issue, PrototypeBuild, RequirementReviewConfig
from .prototype_api import link
from .prototype_artifacts import read_manifest
from .repository_api import RepositoryAPI
from .repository_bindings import resolve_repository
from .repository_transport import RepositoryError
from .wbs import WbsConflict, require_member
from .wbs_update import primary_prd_paths


def binding(project, role):
    try:
        repository, _ = resolve_repository(project, role)
        return repository.pk
    except RepositoryError:
        # A missing binding must not hide the other kind of asset.
        return None


def document(config, repository_id):
    version = config.adopted_sha or config.latest_sha
    if not version or config.repository_id != repository_id:
        return None
    try:
        (path,) = primary_prd_paths(config.paths)
    except WbsConflict:
        return None
    # The existing file endpoint checks the reader's own repository access.
    return {"path": path, "sha": version, "adopted": bool(config.adopted_sha), "repository": repository_id}


def published_targets(project, items):
    if not items or not settings.PROTOTYPE_ENABLED:
        return
    repository_id = binding(project, "prototype")
    if not repository_id:
        return
    builds = (
        PrototypeBuild.objects.filter(
            branch__project=project,
            branch__repository_id=repository_id,
            status="succeeded",
            published_at__isnull=False,
            mode="fixed",
            snapshot__issue__in=list(items),
        )
        .select_related("branch", "prototypereview")
        .order_by("-published_at", "-id")
    )
    seen = set()
    for build in builds:
        issue = build.snapshot["issue"]
        key = (issue, build.branch.target)
        if key in seen:
            continue
        seen.add(key)
        try:
            manifest = read_manifest(build)
        except RepositoryError:
            items[issue]["preview_error"] = True
            continue
        root = link(project.pk, f"builds/{build.pk}/assets/")
        target = {
            "target": build.branch.target,
            "storybook": root + quote(manifest["entry"], safe="/"),
            "app": root + quote(manifest.get("app", manifest["entry"]), safe="/"),
        }
        review = getattr(build, "prototypereview", None)
        if review and str(review.issue_id) == issue:
            target.update(status=review.status, review=link(project.pk, f"reviews/{review.pk}/"))
        items[issue]["prototypes"].append(target)


class RequirementAssets(RepositoryAPI):
    def get(self, request, slug, project_id, issue_id=None):
        project = self.project(request, slug, project_id)
        require_member(request.user, project)
        issues = Issue.issue_objects.filter(project=project)
        if issue_id:
            issues = issues.filter(pk=issue_id)
        configs = (
            RequirementReviewConfig.objects.filter(issue__in=issues, enabled=True)
            .select_related("issue")
            .order_by("-issue__sequence_id")
        )
        docs = binding(project, "documentation")
        items = {
            str(config.issue_id): {
                "id": config.issue_id,
                "identifier": f"{project.identifier}-{config.issue.sequence_id}",
                "name": config.issue.name,
                "document": document(config, docs),
                "adopted": bool(config.adopted_sha),
                "prototypes": [],
            }
            for config in configs
        }
        published_targets(project, items)
        return Response({"results": list(items.values())})
