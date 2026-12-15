# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
import uuid

import pytest
from django.db import close_old_connections

from plane.db.models import ProjectRepositoryBinding, PrototypeBranch, PrototypeBuild
from plane.singularity import prototype_queue as queue
from plane.singularity.prototype_branches import branch_key
from plane.singularity.repository_transport import RepositoryError
from . import test_repository_vault as fixtures

world = fixtures.world

pytestmark = pytest.mark.django_db(transaction=True)
REF = "refs/heads/main"
A, B, C = "a" * 40, "b" * 40, "c" * 40


class Remote:
    def __init__(self, repository):
        self.instance = repository.instance
        self.tips = {REF: A}
        self.generations = {REF: 1}
        self.unavailable = False

    def metadata(self, external_id):
        if self.unavailable:
            raise RepositoryError("upstream_unavailable", 503)
        return {"external_id": external_id}

    def prototype_branch_state(self, repository, ref):
        self.metadata(repository.external_id)
        tip = self.tips.get(ref)
        if tip is None:
            raise RepositoryError("upstream_resource_invisible", 404)
        return {
            "ref": ref,
            "branch_key": branch_key(ref),
            "commit_sha": tip,
            "generation": self.generations.get(ref, 1),
        }


@pytest.fixture
def setup(world):
    _, _, repo, *_ = world
    repo.purpose = "prototype"
    repo.save()
    ProjectRepositoryBinding.objects.create(project=repo.project, prototype_repository=repo)
    return repo.project, repo, Remote(repo)


def enqueue(setup, ref=REF, **kwargs):
    project, _, remote = setup
    return queue.enqueue_current(project, "storybook", ref, remote, **kwargs)


def finish(run, remote, **kwargs):
    archive = {
        "project_id": str(run.branch.project_id),
        "build_id": str(run.pk),
        "source_sha": run.source_sha,
        "sha256": "d" * 64,
    }
    return queue.finish_build(
        run.pk, run.execution_token, execution_stopped=True, archive=archive, provider=remote, **kwargs
    )


def test_abc_latest_pending_and_failed_new_version_preserves_published(setup):
    old = enqueue(setup)
    finish(queue.claim_next("worker-0"), setup[2])
    setup[2].tips[REF] = B
    running = enqueue(setup)
    claimed = queue.claim_next("worker-1")
    setup[2].tips[REF] = C
    pending = enqueue(setup)
    setup[2].tips[REF] = "e" * 40
    newest = enqueue(setup)
    pending.refresh_from_db()
    assert pending.status == "superseded" and pending.reason == "newer_branch_update"
    assert queue.claim_next("worker-2") is None
    finish(claimed, setup[2])
    running.refresh_from_db()
    assert running.status == "succeeded" and running.published_at is None and running.archive_digest
    next_run = queue.claim_next("worker-2")
    assert next_run.pk == newest.pk and next_run.source_sha == "e" * 40
    queue.finish_build(next_run.pk, next_run.execution_token, execution_stopped=True, error="build_failed")
    old.branch.refresh_from_db()
    assert old.branch.published_build_id == old.pk
    assert old.branch.latest_build_id == newest.pk


def test_auto_manual_and_retry_reuse_active_version_but_failed_retry_is_new(setup):
    first = enqueue(setup, trigger="auto", event_key="event-1")
    assert enqueue(setup).pk == first.pk
    running = queue.claim_next("worker")
    assert enqueue(setup, trigger="retry").pk == first.pk
    queue.finish_build(running.pk, running.execution_token, execution_stopped=True, error="download_timeout")
    retried = enqueue(setup, trigger="retry", retry_of=first.pk)
    assert retried.pk != first.pk and retried.retry_of_id == first.pk
    assert enqueue(setup, trigger="auto", event_key="event-1").pk == first.pk
    first.refresh_from_db()
    assert first.status == "failed"


def test_delayed_event_resolves_remote_tip_not_event_arrival_order(setup):
    enqueue(setup, trigger="auto", event_key="first")
    setup[2].tips[REF] = C
    current = enqueue(setup, trigger="auto", event_key="C")
    assert enqueue(setup, trigger="auto", event_key="delayed-B").pk == current.pk
    assert current.source_sha == C
    assert PrototypeBuild.objects.filter(status="queued").count() == 1


def test_delete_recreate_and_old_delete_replay_cannot_publish_old_lifecycle(setup):
    old = enqueue(setup)
    running = queue.claim_next("worker")
    setup[2].tips[REF] = B
    pending = enqueue(setup)
    setup[2].tips.pop(REF)
    assert enqueue(setup, trigger="auto", event_key="delete-1", deletion=True) is None
    pending.refresh_from_db()
    old.branch.refresh_from_db()
    assert pending.status == "cancelled" and old.branch.deleted
    old_lifecycle = old.lifecycle
    setup[2].tips[REF] = A
    recreated = enqueue(setup, trigger="auto", event_key="recreate")
    assert recreated.lifecycle != old_lifecycle
    assert enqueue(setup, trigger="auto", event_key="delete-1", deletion=True) is None
    assert enqueue(setup, trigger="auto", event_key="late-delete", deletion=True) is None
    finish(running, setup[2])
    recreated.branch.refresh_from_db()
    assert not recreated.branch.deleted and recreated.branch.published_build_id is None
    finish(queue.claim_next("worker"), setup[2])
    recreated.branch.refresh_from_db()
    assert recreated.branch.published_build_id == recreated.pk


def test_historical_fixed_build_is_independent_and_never_restores_deleted_entry(setup):
    project, _, remote = setup
    published = enqueue(setup)
    finish(queue.claim_next("worker"), remote)
    fixed = queue.enqueue_fixed(project, "storybook", REF, B)
    other = queue.enqueue_fixed(project, "storybook", REF, B)
    assert fixed.pk != other.pk
    remote.tips.pop(REF)
    enqueue(setup, trigger="auto", event_key="delete", deletion=True)
    running = queue.claim_next("worker")
    assert running.pk == fixed.pk
    finish(running, remote)
    fixed.refresh_from_db()
    published.branch.refresh_from_db()
    assert fixed.status == "succeeded" and fixed.reason == "historical_only"
    assert published.branch.deleted and published.branch.published_build_id is None
    assert PrototypeBuild.objects.get(pk=published.pk).archive_digest


def test_other_branch_and_target_are_not_replaced_and_share_one_slot(setup):
    project, _, remote = setup
    first = enqueue(setup)
    remote.tips["refs/heads/arbitrary/topic"] = A
    second = enqueue(setup, "refs/heads/arbitrary/topic")
    third = queue.enqueue_current(project, "other-target", REF, remote)
    remote.tips[REF] = B
    enqueue(setup)
    first.refresh_from_db()
    assert first.status == "superseded"
    assert queue.claim_next("one").pk == second.pk
    assert queue.claim_next("two") is None
    third.refresh_from_db()
    assert third.status == "queued"


def test_publication_rechecks_remote_even_without_push_notification(setup):
    enqueue(setup)
    running = queue.claim_next("worker")
    setup[2].tips[REF] = B
    finish(running, setup[2])
    running.refresh_from_db()
    running.branch.refresh_from_db()
    assert running.status == "succeeded" and running.reason == "stale_branch_version"
    assert running.branch.published_build_id is None


def test_aba_update_does_not_revalidate_old_execution(setup):
    enqueue(setup)
    running = queue.claim_next("worker")
    setup[2].tips[REF] = B
    enqueue(setup)
    setup[2].tips[REF] = A
    latest = enqueue(setup)
    assert latest.pk != running.pk and latest.version > running.version
    finish(running, setup[2])
    running.branch.refresh_from_db()
    assert running.branch.published_build_id is None


def test_no_release_until_execution_stopped_and_fenced_late_completion(setup):
    enqueue(setup)
    running = queue.claim_next("worker")
    with pytest.raises(RepositoryError, match="execution_not_stopped"):
        queue.finish_build(running.pk, running.execution_token, execution_stopped=False, error="timeout")
    assert queue.claim_next("other") is None
    with pytest.raises(RepositoryError, match="execution_token_mismatch"):
        queue.finish_build(running.pk, uuid.uuid4(), execution_stopped=True, error="timeout")
    queue.finish_build(running.pk, running.execution_token, execution_stopped=True, error="worker_interrupted")
    retry = enqueue(setup, trigger="retry", retry_of=running.pk)
    claimed = queue.claim_next("new-worker")
    assert claimed.pk == retry.pk
    finish(running, setup[2])
    assert queue.claim_next("third") is None
    assert PrototypeBuild.objects.get(pk=running.pk).status == "failed"


def test_remote_unavailable_archives_without_publishing_and_preserves_old(setup):
    old = enqueue(setup)
    finish(queue.claim_next("worker"), setup[2])
    setup[2].tips[REF] = B
    enqueue(setup)
    running = queue.claim_next("worker")
    setup[2].unavailable = True
    finish(running, setup[2])
    running.refresh_from_db()
    old.branch.refresh_from_db()
    assert running.archive_digest and running.reason == "remote_verification_unavailable"
    assert old.branch.published_build_id == old.pk


def test_unbound_repository_and_cross_instance_provider_rejected(setup):
    setup[2].instance = SimpleNamespace(pk=uuid.uuid4())
    with pytest.raises(RepositoryError, match="prototype_provider_mismatch"):
        enqueue(setup)
    ProjectRepositoryBinding.objects.filter(project=setup[0]).delete()
    with pytest.raises(RepositoryError, match="project_repository_binding_required"):
        enqueue(setup)
    assert PrototypeBuild.objects.count() == 0


def test_binding_disabled_before_completion_archives_without_publishing(setup):
    enqueue(setup)
    running = queue.claim_next("worker")
    setup[1].enabled = False
    setup[1].save()
    finish(running, setup[2])
    running.refresh_from_db()
    assert running.status == "succeeded" and running.reason == "binding_changed"


def test_wrong_archive_owner_or_sha_never_releases_or_publishes(setup):
    enqueue(setup)
    run = queue.claim_next("worker")
    with pytest.raises(RepositoryError, match="invalid_prototype_archive"):
        queue.finish_build(
            run.pk,
            run.execution_token,
            execution_stopped=True,
            archive={"project_id": str(uuid.uuid4()), "build_id": str(run.pk), "source_sha": B, "sha256": "d" * 64},
            provider=setup[2],
        )
    assert queue.claim_next("other") is None


def test_missing_branch_manual_does_not_activate_or_build(setup):
    assert enqueue(setup, "refs/heads/missing") is None
    assert not PrototypeBuild.objects.exists()
    assert not PrototypeBranch.objects.filter(deleted=False).exists()


def test_concurrent_enqueue_and_claim_are_serialized_in_postgres(setup):
    project_id, repo_id = setup[0].pk, setup[1].pk

    def submit(_):
        from plane.db.models import Project, ProjectRepository

        close_old_connections()
        try:
            project = Project.objects.get(pk=project_id)
            repo = ProjectRepository.objects.select_related("instance").get(pk=repo_id)
            return queue.enqueue_current(project, "storybook", REF, Remote(repo)).pk
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=4) as pool:
        ids = list(pool.map(submit, range(4)))
    assert len(set(ids)) == 1

    def claim(n):
        close_old_connections()
        try:
            result = queue.claim_next(f"worker-{n}")
            return result.pk if result else None
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(claim, range(4)))
    assert sum(result is not None for result in results) == 1


def test_documentation_binding_revision_does_not_invalidate_prototype(setup):
    run = enqueue(setup)
    claimed = queue.claim_next("worker")
    binding = ProjectRepositoryBinding.objects.get(project=setup[0])
    binding.revision += 1
    binding.save()
    finish(claimed, setup[2])
    run.branch.refresh_from_db()
    assert run.branch.published_build_id == run.pk


def test_missing_repository_is_not_treated_as_branch_deletion(setup):
    run = enqueue(setup)
    finish(queue.claim_next("worker"), setup[2])

    def missing(_):
        raise RepositoryError("upstream_resource_invisible", 404)

    setup[2].metadata = missing
    with pytest.raises(RepositoryError):
        enqueue(setup, trigger="auto", event_key="delete", deletion=True)
    run.branch.refresh_from_db()
    assert not run.branch.deleted and run.branch.published_build_id == run.pk


def test_rename_same_sha_creates_separate_branch_and_retains_old_evidence(setup):
    old = enqueue(setup)
    finish(queue.claim_next("worker"), setup[2])
    new_ref = "refs/heads/renamed/main"
    setup[2].tips[new_ref] = A
    new = enqueue(setup, new_ref)
    assert new.pk != old.pk and new.branch_id != old.branch_id
    finish(queue.claim_next("worker"), setup[2])
    setup[2].tips.pop(REF)
    enqueue(setup, trigger="auto", event_key="delete-main", deletion=True)
    old.branch.refresh_from_db()
    new.branch.refresh_from_db()
    assert old.branch.deleted and old.branch.ref == REF
    assert new.branch.published_build_id == new.pk
    assert PrototypeBuild.objects.get(pk=old.pk).snapshot["ref"] == REF


def test_different_projects_same_branch_do_not_replace_each_other(setup):
    from plane.db.models import Project, ProjectRepository

    project, repo, remote = setup
    other = Project.objects.create(name="Same display name", identifier="OTHER", workspace=project.workspace)
    other_repo = ProjectRepository.objects.create(
        project=other, instance=repo.instance, external_id="different", path="team/other", purpose="prototype"
    )
    ProjectRepositoryBinding.objects.create(project=other, prototype_repository=other_repo)
    first = enqueue(setup)
    second = queue.enqueue_current(other, "storybook", REF, Remote(other_repo))
    remote.tips[REF] = B
    enqueue(setup)
    first.refresh_from_db()
    second.refresh_from_db()
    assert first.status == "superseded" and second.status == "queued"
    assert queue.claim_next("worker").pk == second.pk


def test_retry_uses_current_sha_not_failed_sha_and_delete_cancels_retry(setup):
    first = enqueue(setup)
    run = queue.claim_next("worker")
    queue.finish_build(run.pk, run.execution_token, execution_stopped=True, error="download_timeout")
    setup[2].tips[REF] = C
    retry = enqueue(setup, trigger="retry", retry_of=first.pk)
    assert retry.source_sha == C
    setup[2].tips.pop(REF)
    enqueue(setup, trigger="auto", event_key="delete-retry", deletion=True)
    retry.refresh_from_db()
    assert retry.status == "cancelled"
    assert queue.claim_next("worker") is None


def test_conflicting_duplicate_event_and_cross_branch_retry_rejected(setup):
    first = enqueue(setup, trigger="auto", event_key="same-event")
    with pytest.raises(RepositoryError, match="conflicting_prototype_event"):
        enqueue(setup, trigger="auto", event_key="same-event", deletion=True)
    claimed = queue.claim_next("worker")
    queue.finish_build(claimed.pk, claimed.execution_token, execution_stopped=True, error="build_failed")
    setup[2].tips["refs/heads/other"] = B
    with pytest.raises(RepositoryError, match="invalid_prototype_retry"):
        enqueue(setup, "refs/heads/other", trigger="retry", retry_of=first.pk)


def test_fast_same_sha_recreation_invalidates_running_task_without_observing_absence(setup):
    old = enqueue(setup, trigger="auto", event_key="create-old")
    running = queue.claim_next("worker")
    # Delete and recreate occurred remotely before either notification arrived.
    setup[2].generations[REF] = 2
    assert enqueue(setup, trigger="auto", event_key="delete-old", deletion=True) is None
    new = enqueue(setup, trigger="auto", event_key="create-new")
    assert new.pk != old.pk and new.lifecycle != old.lifecycle
    assert enqueue(setup, trigger="auto", event_key="create-new").pk == new.pk
    finish(running, setup[2])
    new.branch.refresh_from_db()
    assert new.branch.published_build_id is None
    finish(queue.claim_next("worker"), setup[2])
    new.branch.refresh_from_db()
    assert new.branch.published_build_id == new.pk
    enqueue(setup, trigger="auto", event_key="create-old")
    enqueue(setup, trigger="auto", event_key="old-delete-redelivery", deletion=True)
    new.branch.refresh_from_db()
    assert new.branch.published_build_id == new.pk and new.branch.lifecycle == new.lifecycle


def test_stale_remote_generation_cannot_rewind_branch(setup):
    setup[2].generations[REF] = 5
    current = enqueue(setup)
    setup[2].generations[REF] = 3
    with pytest.raises(RepositoryError, match="stale_prototype_observation"):
        enqueue(setup)
    current.branch.refresh_from_db()
    assert current.branch.source_generation == 5


def test_finish_detects_unnotified_recreation_even_after_new_branch_returns_to_old_sha(setup):
    setup[2].tips[REF] = B
    enqueue(setup)
    run = queue.claim_next("worker")
    # A new incarnation starts at A then advances to B before the old build ends.
    setup[2].generations[REF] = 2
    finish(run, setup[2])
    run.refresh_from_db()
    run.branch.refresh_from_db()
    assert run.reason == "stale_branch_version" and run.branch.published_build_id is None
    assert run.branch.source_generation == 2


def test_sha_only_provider_cannot_claim_lifecycle_verified(setup):
    setup[2].prototype_branch_state = None
    with pytest.raises(RepositoryError, match="prototype_lifecycle_evidence_required"):
        enqueue(setup)
    assert PrototypeBuild.objects.count() == 0


def test_delete_wakeup_observing_new_generation_withdraws_old_preview_without_building(setup):
    old = enqueue(setup)
    finish(queue.claim_next("worker"), setup[2])
    setup[2].generations[REF] = 2
    assert enqueue(setup, trigger="auto", event_key="delayed-delete", deletion=True) is None
    old.branch.refresh_from_db()
    assert old.branch.source_generation == 2
    assert old.branch.published_build_id is None
    assert old.branch.lifecycle != old.lifecycle
    assert PrototypeBuild.objects.count() == 1
    assert PrototypeBuild.objects.get(pk=old.pk).archive_digest
