# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

import json
from unittest.mock import patch

import pytest
from rest_framework.test import APIClient
from plane.db.models import Project, ProjectMember, ProjectRepositoryBinding, WorkspaceMember, PrototypeBuild
from plane.singularity import prototype_queue as queue
from plane.singularity.prototype_artifacts import archive_build
from . import test_repository_vault as fixtures

world = fixtures.world
pytestmark = pytest.mark.django_db


@pytest.fixture
def preview(world, tmp_path, settings):
    settings.PROTOTYPE_ENABLED = True
    settings.PROTOTYPE_URL_PREFIX = "/prototype"
    settings.PROTOTYPE_ARTIFACT_ROOT = str(tmp_path / "archives")
    user, other, repo, *_ = world
    repo.purpose = "prototype"
    repo.save()
    ProjectRepositoryBinding.objects.create(project=repo.project, prototype_repository=repo)
    source = tmp_path / "build"
    source.mkdir()
    (source / "project.config.json").write_text(
        json.dumps(
            {
                "projectId": str(repo.project_id),
                "targets": [{"id": "kiosk", "output": "app", "storybook": {"output": "stories"}}],
            }
        )
    )
    for directory in ("app", "stories", "packages/prototype-player/dist"):
        (source / directory).mkdir(parents=True)
        (source / directory / "index.html").write_text("private prototype")
    (source / "stories/index.json").write_text('{"entries":{"story":{}}}')
    (source / "stories/app.js").write_text("private script")
    run = queue.enqueue_fixed(repo.project, "kiosk", "refs/heads/main", "a" * 40)
    run = queue.claim_next("test-worker")
    evidence = archive_build(run, source)
    run = queue.finish_build(run.pk, run.execution_token, execution_stopped=True, archive=evidence)
    client = APIClient()
    client.force_authenticate(user)
    base = f"/prototype/projects/{repo.project_id}/"
    return user, other, repo, run, client, base


def test_fixed_root_and_all_resources_are_authorized_and_no_store(preview):
    _, _, _, run, client, base = preview
    for suffix in ("", "assets/stories/index.html", "assets/stories/index.json", "assets/stories/app.js"):
        response = client.get(base + f"builds/{run.pk}/" + suffix)
        assert response.status_code == 200
        assert response["Cache-Control"] == "private, no-store"
        assert response["X-Frame-Options"] == "SAMEORIGIN"
    assert str(run.pk).encode() in client.get(base + f"builds/{run.pk}/").content
    client.force_authenticate(None)
    response = client.get(base + f"builds/{run.pk}/assets/stories/app.js")
    assert response.status_code in (401, 403)
    assert b"private script" not in response.content


@pytest.mark.parametrize("change", ["project", "workspace", "inactive"])
def test_permission_removal_blocks_the_next_static_resource(preview, change):
    user, _, repo, run, client, base = preview
    if change == "project":
        ProjectMember.objects.filter(project=repo.project, member=user).update(is_active=False)
    elif change == "workspace":
        WorkspaceMember.objects.filter(workspace=repo.project.workspace, member=user).update(is_active=False)
    else:
        user.is_active = False
        user.save()
    response = client.get(base + f"builds/{run.pk}/assets/stories/app.js")
    assert response.status_code in (403, 404)
    assert b"private script" not in response.content


def test_wrong_project_build_rejected_even_with_membership_in_both(preview):
    user, _, repo, run, client, _ = preview
    other = Project.objects.create(workspace=repo.project.workspace, name="same", identifier="ALT", network=0)
    ProjectMember.objects.create(project=other, workspace=other.workspace, member=user, role=20)
    response = client.get(f"/prototype/projects/{other.pk}/builds/{run.pk}/assets/stories/app.js")
    assert response.status_code == 404
    assert b"private script" not in response.content


def test_fixed_preview_survives_deletion_and_new_publication(preview):
    _, _, _, run, client, base = preview
    branch = run.branch
    branch.deleted = False
    branch.published_build = run
    branch.save()
    url = base + f"builds/{run.pk}/"
    assert client.get(base + "branches/main/")["Location"] == url
    branch.deleted = True
    branch.published_build = None
    branch.save()
    assert client.get(base + "branches/main/").status_code == 410
    assert client.get(url).status_code == 200


def test_failed_latest_build_keeps_old_fixed_preview(preview):
    _, _, repo, run, client, base = preview
    failed = queue.enqueue_fixed(repo.project, "kiosk", "refs/heads/main", "b" * 40)
    failed.status = "failed"
    failed.save()
    run.branch.deleted = False
    run.branch.published_build = run
    run.branch.latest_build = failed
    run.branch.save()
    response = client.get(base + "branches/main/")
    assert response["Location"] == base + f"builds/{run.pk}/"
    assert b"failed" in client.get(response["Location"]).content


def test_portal_and_home_use_project_uuid_and_declared_main(preview):
    _, _, repo, _, client, base = preview
    assert str(repo.project_id).encode() in client.get("/prototype/").content
    assert client.get(base)["Location"] == base + "branches/main/"


def test_service_worker_and_unknown_files_not_served(preview):
    _, _, _, run, client, base = preview
    assert client.get(base + f"builds/{run.pk}/assets/stories/app.js", HTTP_SERVICE_WORKER="script").status_code == 404
    assert client.get(base + f"builds/{run.pk}/assets/project.config.json").status_code == 404


def test_fixed_build_request_uses_verified_sha_and_persists_actor(preview):
    user, _, _, _, client, base = preview
    with patch("plane.singularity.prototype_api.RepositoryProvider") as provider:
        provider.return_value.resolve.return_value = ({}, "root", "b" * 40)
        response = client.post(
            base + "status/",
            {"mode": "fixed", "ref": "refs/heads/main", "target": "kiosk", "source_sha": "b" * 40},
            format="json",
        )
    assert response.status_code == 202
    row = PrototypeBuild.objects.get(pk=response.data["id"])
    assert row.mode == "fixed" and row.snapshot["requested_by"] == str(user.pk)
    assert row.source_sha == "b" * 40


def test_guest_cannot_enqueue_and_session_write_needs_csrf(preview):
    user, _, repo, _, client, base = preview
    ProjectMember.objects.filter(project=repo.project, member=user).update(role=5)
    assert client.post(base + "status/", {}, format="json").status_code == 403
    client = APIClient(enforce_csrf_checks=True)
    client.force_login(user)
    assert client.post(base + "status/", {}, format="json").status_code == 403


def test_disabled_feature_exposes_no_artifact(preview, settings):
    _, _, _, run, client, base = preview
    settings.PROTOTYPE_ENABLED = False
    assert client.get(base + f"builds/{run.pk}/assets/stories/app.js").status_code == 404


def test_pinned_review_lifecycle(preview):
    from plane.db.models import Issue, RequirementReviewConfig, RequirementReviewRun, RequirementAdoption
    from plane.singularity import prototype_reviews as reviews

    user, other, repo, row, client, base = preview
    issue = Issue.objects.create(project=repo.project, workspace=repo.project.workspace, name="pay")
    config = RequirementReviewConfig.objects.create(
        issue=issue,
        repository=repo,
        owner=user,
        binding_revision=1,
        draft_branch="draft/main",
        adopted_branch="main",
        adopted_sha="b" * 40,
        paths=["doc"],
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
    row.snapshot.update(issue=str(issue.pk), adoption=str(adoption.pk))
    row.save()
    endpoint = base + f"issues/{issue.pk}/"
    with (
        patch.object(reviews, "current_input", return_value=config),
        patch.object(reviews, "verify_tip", return_value=repo),
    ):
        assert client.get(endpoint).status_code == 200
        submit = {"submit": str(row.pk)}
        assert client.post(endpoint, submit, format="json").status_code == 409
        assert client.post(endpoint, {"publish": str(row.pk)}, format="json").status_code == 200
        data = client.post(endpoint, submit, format="json")
        assert data.status_code == 201
        url = data.json()["url"]
        assert client.post(endpoint, submit, format="json").json()["url"] == url
        assert client.get(url).status_code == 200
        assert client.post(url, {"decision": "approved"}, format="json").status_code == 403
        confirm = {"decision": "approved", "confirmed": "yes"}
        client.force_authenticate(other, token="machine")
        assert client.post(url, confirm, format="json").status_code == 403
        client.force_authenticate(other)
        assert client.post(url, {**confirm, "decision": "changes_requested"}, format="json").status_code == 400
        client.force_authenticate(user)
        assert client.post(url, confirm, format="json").status_code == 200
        assert client.post(url, confirm, format="json").status_code == 409
