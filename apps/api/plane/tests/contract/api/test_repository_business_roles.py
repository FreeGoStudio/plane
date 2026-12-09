# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

"""Business-role authorization through member APIs and the existing GitLab reconciler."""

import json

import pytest
from plane.db.models import ProjectMember, WorkspaceMember, RepositoryMemberGrant, RepositoryRegistration
from plane.singularity.repository_management import process_project
from plane.singularity.repository_registration import process_registration
from . import test_repository_management as fixtures
from .test_repository_management import initialize, link
from .test_repository_api import login, endpoint
from .test_repository_registration import register

world = fixtures.world
enabled = fixtures.enabled
managed = fixtures.managed
pytestmark = pytest.mark.django_db


def member_url(repo, member=None):
    base = f"/api/workspaces/{repo.project.workspace.slug}/projects/{repo.project_id}/members/"
    return base + f"{member.pk}/" if member else base


def configure_member(managed, roles, role=15):
    alice, bob, repo, client = managed
    link(alice, repo, 11)
    link(bob, repo, 12)
    member = ProjectMember.objects.get(project=repo.project, member=bob)
    member.role, member.business_roles = role, roles
    member.save()
    return member


@pytest.mark.parametrize(
    "roles,expected",
    [
        ([], (30, 30, 30)),
        (["product_manager"], (30, 30, 20)),
        (["developer"], (30, 30, 30)),
        (["tester"], (30, 20, 20)),
        (["product_manager", "tester"], (30, 30, 20)),
        (["developer", "tester"], (30, 30, 30)),
        (["developer", "product_manager", "tester"], (30, 30, 30)),
    ],
)
def test_roles_control_each_repository_and_report_the_same_default(managed, roles, expected):
    alice, bob, repo, client = managed
    configure_member(managed, roles)
    binding = initialize(managed)
    for repository, level in zip((binding.documentation_repository, binding.prototype_repository, repo), expected):
        assert client.direct[(repository.external_id, "12")] == level
        response = login(alice).get(endpoint(repo) + f"{repository.pk}/members/")
        assert response.status_code == 200
        row = next(row for row in response.json()["results"] if row["user_id"] == str(bob.pk))
        assert row["business_roles"] == roles
        assert row["default_access"] == row["desired_access"] == row["effective_access"] == level
    for protection in client.protections.values():
        assert protection["push_access_levels"][0]["access_level"] == 0
        assert protection["merge_access_levels"][0]["access_level"] == 40


@pytest.mark.parametrize("role,level", [(20, 40), (5, 20)])
@pytest.mark.parametrize("roles", [["developer"], ["product_manager"], ["tester"]])
def test_business_roles_do_not_change_admin_or_guest_mapping(managed, role, level, roles):
    _, _, repo, client = managed
    configure_member(managed, roles, role)
    binding = initialize(managed)
    assert all(
        client.direct[(r.external_id, "12")] == level
        for r in (binding.documentation_repository, binding.prototype_repository, repo)
    )


def test_browser_edit_downgrade_clear_and_removal_reuse_sync(managed):
    alice, bob, repo, client = managed
    member = configure_member(managed, [])
    initialize(managed)
    browser = login(alice)
    response = browser.patch(
        member_url(repo, member), json.dumps({"business_roles": ["tester"]}), content_type="application/json"
    )
    assert response.status_code == 200, response.content
    member.refresh_from_db()
    assert member.role == 15 and member.business_roles == ["tester"]
    roster = browser.get(member_url(repo)).json()
    assert next(row for row in roster if row["member"] == str(bob.pk))["business_roles"] == ["tester"]
    process_project(repo.project_id, client)
    grant = RepositoryMemberGrant.objects.get(repository=repo, user=bob)
    assert grant.applied_access == grant.effective_access == 20
    assert client.direct[("1", "12")] == 20
    response = browser.patch(
        member_url(repo, member), json.dumps({"business_roles": []}), content_type="application/json"
    )
    assert response.status_code == 200
    process_project(repo.project_id, client)
    assert client.direct[("1", "12")] == 30
    assert browser.delete(member_url(repo, member)).status_code == 204
    process_project(repo.project_id, client)
    assert ("1", "12") not in client.direct


@pytest.mark.parametrize("invalid", [["manager"], "developer", None, ["tester", "tester"], [30], {"developer": True}])
def test_invalid_roles_do_not_change_membership(managed, invalid):
    alice, _, repo, _ = managed
    member = configure_member(managed, ["tester"])
    response = login(alice).patch(
        member_url(repo, member), json.dumps({"business_roles": invalid}), content_type="application/json"
    )
    assert response.status_code == 400, response.content
    member.refresh_from_db()
    assert member.business_roles == ["tester"]


@pytest.mark.parametrize("role", [5, 15])
def test_non_admin_cannot_assign_business_roles(managed, role):
    _, bob, repo, _ = managed
    member = configure_member(managed, [], role)
    WorkspaceMember.objects.filter(member=bob, workspace=repo.project.workspace).update(role=role)
    response = login(bob).patch(
        member_url(repo, member), json.dumps({"business_roles": ["developer"]}), content_type="application/json"
    )
    assert response.status_code == 403
    member.refresh_from_db()
    assert member.business_roles == []


@pytest.mark.parametrize("override", [0, 20, 30, 40])
def test_explicit_repository_override_still_takes_priority(managed, override):
    alice, bob, repo, client = managed
    configure_member(managed, ["tester"])
    initialize(managed)
    url = endpoint(repo) + f"{repo.pk}/members/"
    response = login(alice).patch(
        url + f"{bob.pk}/",
        json.dumps({"expected_revision": 0, "access_override": override}),
        content_type="application/json",
    )
    assert response.status_code == 202
    process_project(repo.project_id, client)
    assert client.direct.get(("1", "12"), 0) == override
    row = next(row for row in login(alice).get(url).json()["results"] if row["user_id"] == str(bob.pk))
    assert row["default_access"] == 20
    assert row["desired_access"] == row["effective_access"] == override


def test_downgrade_reports_inherited_access_instead_of_claiming_revocation(managed):
    _, bob, repo, client = managed
    member = configure_member(managed, ["developer"])
    initialize(managed)
    client.inherited[("1", "12")] = 40
    member.business_roles = ["tester"]
    member.save()
    process_project(repo.project_id, client)
    grant = RepositoryMemberGrant.objects.get(repository=repo, user=bob)
    assert client.direct[("1", "12")] == grant.desired_access == grant.applied_access == 20
    assert grant.effective_access == 40


@pytest.mark.parametrize("roles,expected", [(["tester"], 20), (["product_manager"], 20), (["developer"], 30)])
def test_registered_repositories_use_the_same_business_role_mapping(managed, roles, expected):
    alice, bob, repo, client = managed
    configure_member(managed, roles)
    response = register(login(alice), repo)
    assert response.status_code == 202, response.content
    row = RepositoryRegistration.objects.get(project=repo.project)
    client.projects["500"] = {"id": 500, "path_with_namespace": "external/source", "default_branch": "main"}
    process_registration(row.pk, client)
    row.refresh_from_db()
    assert row.status == "ready"
    assert client.direct[("500", "12")] == expected
    grant = RepositoryMemberGrant.objects.get(repository=row.repository, user=bob)
    assert grant.effective_access == expected
