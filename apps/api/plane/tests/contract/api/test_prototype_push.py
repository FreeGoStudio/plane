# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

import hashlib
import json
from unittest.mock import Mock

import pytest
from rest_framework.test import APIClient

from plane.db.models import ProjectRepositoryBinding, PrototypeExecutor, PrototypePush, PrototypeBuild, PrototypeBranch
from plane.singularity import prototype_push as push, prototype_queue as queue
from plane.singularity.repository_provider import RepositoryProvider
from plane.singularity.repository_transport import RepositoryError
from . import test_repository_vault as fixtures

world = fixtures.world
pytestmark = pytest.mark.django_db
ZERO, A, B = "0" * 40, "a" * 40, "b" * 40
REF = "refs/heads/feature/one"


def activity(event, action, version):
    return {
        "id": event,
        "project_id": 1,
        "push_data": {"action": action, "ref_type": "branch", "ref": "feature/one", "commit_to": version},
    }


@pytest.fixture
def source(world, settings, monkeypatch):
    settings.PROTOTYPE_ENABLED = True
    settings.PROTOTYPE_URL_PREFIX = "/api/prototype"
    actor, _, repo, *_ = world
    repo.purpose = "prototype"
    repo.save()
    ProjectRepositoryBinding.objects.create(project=repo.project, prototype_repository=repo)
    PrototypeExecutor.objects.create(repository=repo, hook_digest=hashlib.sha256(b"secret").hexdigest())
    remote = RepositoryProvider(repo.instance, "test")
    remote.http = Mock()
    remote.http.get.return_value = [activity(10, "created", A)]
    remote.branch = Mock(return_value={"commit_sha": A})
    remote.metadata = Mock()
    remote.file = Mock(
        side_effect=lambda r, v, p: {
            "commit_sha": v,
            "content": json.dumps({"projectId": str(repo.project_id), "targets": [{"id": "web"}, {"id": "tablet"}]}),
        }
    )
    monkeypatch.setattr(push, "provider_for", lambda r: remote)
    client = APIClient()

    def deliver(key="one", before=ZERO, after=A, ref=REF, token="secret", project=1):
        return client.post(
            f"/api/prototype/push/{repo.pk}/",
            {"object_kind": "push", "project_id": project, "ref": ref, "before": before, "after": after},
            format="json",
            HTTP_X_GITLAB_EVENT="Push Hook",
            HTTP_X_GITLAB_TOKEN=token,
            HTTP_X_GITLAB_EVENT_UUID=key,
        )

    return repo, remote, deliver, actor


def test_auth_binding_conflicts_and_duplicate_push(source):
    repo, remote, deliver, _ = source
    assert deliver(token="other").status_code == 403
    assert deliver(project=2).status_code == 400
    assert deliver(ref="refs/tags/release").status_code == 400
    assert not PrototypePush.objects.exists()
    assert deliver().status_code == 202
    assert deliver().json()["duplicate"]
    assert deliver(after=B).status_code == 400
    assert push.process_next()
    assert not push.process_next()
    assert deliver(key="redelivery").status_code == 202
    assert push.process_next()
    assert set(PrototypeBuild.objects.values_list("branch__target", "trigger", "source_sha")) == {
        ("web", "auto", A),
        ("tablet", "auto", A),
    }
    assert PrototypeBuild.objects.count() == 2
    ProjectRepositoryBinding.objects.filter(project=repo.project).update(prototype_repository=None)
    assert deliver(key="detached").status_code == 404


def test_recreated_same_sha_fences_old_claim_and_late_deletion(source):
    repo, remote, deliver, actor = source
    deliver()
    push.process_next()
    running = queue.claim_next("one")
    remote.http.get.return_value = [
        activity(12, "created", A),
        activity(11, "removed", None),
        activity(10, "created", A),
    ]
    result = queue.finish_build(
        running.pk,
        running.execution_token,
        execution_stopped=True,
        provider=remote,
        archive={"project_id": str(repo.project_id), "build_id": str(running.pk), "source_sha": A, "sha256": "d" * 64},
    )
    assert result.reason == "stale_branch_version" and not result.published_at
    deliver(key="recreate")
    push.process_next()
    deliver(key="delete", before=A, after=ZERO)
    push.process_next()
    assert PrototypeBranch.objects.filter(deleted=False, source_generation=12).count() == 2
    assert PrototypeBuild.objects.filter(status="queued").count() == 2
    client = APIClient()
    client.force_authenticate(actor)
    page = client.get(f"/api/prototype/projects/{repo.project_id}/")
    assert page.status_code == 200 and b"feature/one" in page.content and b"?target=web" in page.content
    remote.http.get.return_value = [activity(13, "removed", None)]
    remote.branch.side_effect = RepositoryError("upstream_resource_invisible", 404)
    deliver(key="delete2", before=A, after=ZERO)
    push.process_next()
    assert not PrototypeBranch.objects.filter(deleted=False).exists()
    assert not PrototypeBuild.objects.filter(status="queued").exists()


def test_ref_event_gap_defers_and_wrong_project_cannot_build(source):
    repo, remote, deliver, _ = source
    remote.branch.return_value = {"commit_sha": B}
    deliver(before=A, after=B)
    push.process_next()
    assert PrototypePush.objects.get().status == "pending"
    remote.http.get.return_value = [activity(11, "pushed", B), activity(10, "created", A)]
    remote.file.side_effect = lambda r, v, p: {"commit_sha": v, "content": '{"projectId":"elsewhere"}'}
    deliver(key="second", before=A, after=B)
    push.process_next()
    assert PrototypePush.objects.get(event_key="second").status == "failed"
    assert not PrototypeBuild.objects.exists()


def test_out_of_order_and_unconfirmed_deletion(source):
    repo, remote, deliver, _ = source
    remote.branch.return_value = {"commit_sha": B}
    remote.http.get.return_value = [activity(11, "pushed", B), activity(10, "created", A)]
    deliver()
    push.process_next()
    assert PrototypePush.objects.get().status == "obsolete"
    assert not PrototypeBuild.objects.exists()
    remote.http.get.side_effect = RepositoryError("upstream_resource_invisible", 404)
    with pytest.raises(RepositoryError, match="prototype_history_unavailable"):
        push.observed_state(remote, repo, REF)


def test_automatic_subscription_reuses_healthy_reader_and_hook(source, settings, monkeypatch):
    from plane.singularity import prototype_executor as executor
    from plane.singularity.prototype_provider import provider_for
    from django.utils import timezone

    repo, remote, _, _ = source
    repo.instance.company_primary = True
    repo.instance.save()
    settings.SINGULARITY_COMPANY_URL = "https://company.test"
    monkeypatch.setenv("PROTOTYPE_PUSH_BASE_URL", "http://api.test/api/prototype")
    monkeypatch.setattr(RepositoryProvider, "actor", lambda self: ("12", "reader"))
    monkeypatch.setattr(RepositoryProvider, "metadata", lambda self, pk: {})
    hooks = []
    calls = []

    def call(method, path, **kwargs):
        calls.append((method, path))
        if method == "POST" and path.endswith("/access_tokens"):
            assert kwargs["json"]["scopes"] == ["read_api", "read_repository"]
            assert kwargs["json"]["access_level"] == 20
            return dict(id=32, user_id=12, token="reader-material", expires_at=kwargs["json"]["expires_at"])
        if method == "GET" and path.endswith("/access_tokens/32"):
            return dict(active=True, revoked=False)
        if method == "GET" and path.endswith("/hooks"):
            return hooks
        if method == "POST" and path.endswith("/hooks"):
            hooks.append(dict(id=9, **kwargs["json"]))
            return hooks[0]
        raise AssertionError(path)

    client = Mock(call=call)
    executor.maintain_prototype_executors(client)
    assert PrototypeExecutor.objects.get().status == "ready"
    assert provider_for(repo).http.token == "reader-material"
    assert hooks[0]["url"].endswith(f"/push/{repo.pk}/")
    PrototypeExecutor.objects.update(next_check_at=timezone.now())
    executor.maintain_prototype_executors(client)
    assert len([method for method, path in calls if method == "POST"]) == 2
