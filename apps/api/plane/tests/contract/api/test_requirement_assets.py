# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

import pytest
from django.utils import timezone

from plane.db.models import (
    Issue,
    ProjectMember,
    ProjectRepository,
    ProjectRepositoryBinding,
    PrototypeBuild,
    PrototypeReview,
    RequirementAdoption,
    RequirementReviewConfig,
    RequirementReviewRun,
)
from . import test_prototype_api as fixtures

world = fixtures.world
preview = fixtures.preview
pytestmark = pytest.mark.django_db


@pytest.fixture
def assets(preview, settings):
    settings.SINGULARITY_REPOSITORIES_ENABLED = True
    user, _, repo, build, client, base = preview
    project = repo.project
    docs = ProjectRepository.objects.create(
        project=project, instance=repo.instance, external_id="2", purpose="documentation", path="team/docs"
    )
    ProjectRepositoryBinding.objects.filter(project=project).update(documentation_repository=docs)
    issue = Issue.objects.create(project=project, workspace=project.workspace, name="pay")
    config = RequirementReviewConfig.objects.create(
        issue=issue,
        repository=docs,
        owner=user,
        binding_revision=1,
        draft_branch="draft/pay",
        adopted_branch="pay",
        adopted_sha="b" * 40,
        latest_sha="c" * 40,
        paths=["requirements/pay"],
    )
    run = RequirementReviewRun.objects.create(config=config, source_sha="b" * 40, input_digest="x", snapshot={})
    adoption = RequirementAdoption.objects.create(
        config=config,
        run=run,
        actor=user,
        merged_sha="b" * 40,
        source_sha="b" * 40,
        target_sha="a" * 40,
        config_revision=1,
        status="completed",
        kind="ai_passed",
        request_key="test",
    )
    build.snapshot.update(issue=str(issue.pk), adoption=str(adoption.pk))
    build.save()
    url = f"/api/singularity/v1/workspaces/vault/projects/{project.pk}/requirements/"
    return client, url, config, build, adoption, base


def test_list_and_detail_match_published_version_and_review(assets):
    client, url, config, build, adoption, base = assets
    detail = url + f"{config.pk}/"
    response = client.get(url)
    assert response.status_code == 200
    item = response.json()["results"][0]
    assert item["document"]["path"] == "requirements/pay/prd.md"
    assert item["document"]["sha"] == "b" * 40
    assert item["prototypes"] == []
    build.published_at = timezone.now()
    build.save()
    review = PrototypeReview.objects.create(
        build=build, issue=config.issue, adoption=adoption, submitter=config.owner, digest=build.archive_digest
    )
    item = client.get(detail).json()["results"][0]
    assert item == client.get(url).json()["results"][0]
    (target,) = item["prototypes"]
    assert target["review"] == base + f"reviews/{review.pk}/"
    assert target["status"] == "pending"
    for key, suffix in (("app", "app/index.html"), ("storybook", "stories/index.html")):
        assert target[key] == base + f"builds/{build.pk}/assets/{suffix}"
        assert client.get(target[key]).content == b"private prototype"
    PrototypeBuild.objects.filter(pk=build.pk).update(status="failed")
    assert client.get(detail).json()["results"][0]["prototypes"] == []


def test_draft_and_unavailable_document(assets):
    client, url, config, *_ = assets
    config.adopted_sha = ""
    config.save()
    doc = client.get(url).json()["results"][0]["document"]
    assert not doc["adopted"] and doc["sha"] == "c" * 40
    config.paths = ["x", "y"]
    config.save()
    assert client.get(url).json()["results"][0]["document"] is None
    config.enabled = False
    config.save()
    assert client.get(url).json()["results"] == []


def test_membership_and_binding_are_rechecked(assets):
    client, url, config, *_ = assets
    assert client.get(url.replace("vault", "other")).status_code == 404
    ProjectRepositoryBinding.objects.filter(project=config.issue.project).update(documentation_repository=None)
    assert client.get(url).json()["results"][0]["document"] is None
    ProjectMember.objects.filter(project=config.issue.project, member=config.owner).update(is_active=False)
    assert client.get(url).status_code in (403, 404)
    client.force_authenticate(None)
    assert client.get(url).status_code in (401, 403)
