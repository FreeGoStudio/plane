# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

"""Transactional build queue, used by authenticated ingress and the trusted worker.

These are internal services, not authorization endpoints. Callers must check the
actor's project permissions and supply that binding's authenticated read provider.
Remote reads occur under the queue mutex: no prefetched webhook SHA is trusted.
The mutex is held only for state transitions, never for a build's execution.

The provider adapter must implement prototype_branch_state(repository, ref):
{ref, commit_sha, generation}. The positive, monotonic generation identifies the
remote branch incarnation, not a commit timestamp, webhook arrival counter or SHA.
It must detect deletion/recreation even when the SHA is unchanged. Both enqueue
and completion require a current, consistent observation. The plain GitLab
branches API alone cannot satisfy this contract. An adapter without this evidence
is rejected, rather than assigning a fabricated generation. GitLab activity and live branch reads
are reconciled by the push adapter.
"""

import re
import uuid
from django.db import transaction
from django.utils import timezone
from plane.db.models import (
    Project,
    ProjectRepositoryBinding,
    PrototypeBranch,
    PrototypeBranchEvent,
    PrototypeBuild,
    PrototypeQueueLock,
)
from .prototype_branches import branch_key
from .repository_bindings import resolve_repository
from .repository_provider import sha
from .repository_transport import RepositoryError


def _lock():
    PrototypeQueueLock.objects.get_or_create(pk=1)
    PrototypeQueueLock.objects.select_for_update().get(pk=1)


def _binding(project):
    # Same project lock as repository configuration, followed by its binding.
    Project.objects.select_for_update().get(pk=project.pk)
    binding = ProjectRepositoryBinding.objects.select_for_update().filter(project=project).first()
    repository, revision = resolve_repository(project, "prototype")
    return repository, revision, binding


def _group(project, repository, target, ref):
    key = branch_key(ref)
    if not isinstance(target, str) or not target or len(target) > 255 or any(ord(c) < 32 for c in target):
        raise RepositoryError("invalid_prototype_target")
    branch, _ = PrototypeBranch.objects.get_or_create(
        project=project,
        repository=repository,
        target=target,
        ref=ref,
        defaults={"branch_key": key},
    )
    return branch


def _tip(provider, repository, ref):
    if provider is None or provider.instance.pk != repository.instance_id:
        raise RepositoryError("prototype_provider_mismatch")
    # A repository 404/authorization failure must not be mistaken for branch deletion.
    provider.metadata(repository.external_id)
    observe = getattr(provider, "prototype_branch_state", None)
    if not callable(observe):
        raise RepositoryError("prototype_lifecycle_evidence_required", 409)
    try:
        result = observe(repository, ref)
    except RepositoryError as error:
        if error.code == "upstream_resource_invisible" and error.status == 404:
            return None
        raise
    if not isinstance(result, dict) or result.get("ref") != ref:
        raise RepositoryError("invalid_upstream_response", 502)
    generation = result.get("generation")
    if type(generation) is not int or not 1 <= generation <= 9223372036854775807:
        raise RepositoryError("prototype_lifecycle_evidence_required", 409)
    event = result.get("event", 0)
    if type(event) is not int or not 0 <= event <= 9223372036854775807:
        raise RepositoryError("invalid_upstream_response", 502)
    return sha(result.get("commit_sha")).lower(), generation, event


def _observe(branch, tip):
    if tip is None:
        if not branch.deleted:
            branch.deleted = True
            branch.published_build = None
            branch.save()
        PrototypeBuild.objects.filter(branch=branch, mode="publish", status="queued").update(
            status="cancelled", reason="branch_deleted", finished_at=timezone.now()
        )
        return
    source_sha, generation, event = tip
    if generation < branch.source_generation or event < branch.source_event:
        raise RepositoryError("stale_prototype_observation", 409)
    recreated = generation > branch.source_generation
    if branch.deleted or recreated or branch.source_sha != source_sha or event != branch.source_event:
        if branch.deleted or recreated:
            branch.lifecycle = uuid.uuid4()
            branch.version = 0
            branch.latest_build = None
            branch.published_build = None
        branch.deleted = False
        branch.source_generation = generation
        branch.source_event = event
        branch.source_sha = source_sha
        branch.version += 1
        branch.save()
        PrototypeBuild.objects.filter(branch=branch, mode="publish", status="queued").update(
            status="superseded", reason="newer_branch_update", finished_at=timezone.now()
        )


def _create(branch, repository, revision, source_sha, mode, trigger, retry_of=None):
    return PrototypeBuild.objects.create(
        branch=branch,
        lifecycle=branch.lifecycle,
        version=branch.version,
        source_sha=source_sha,
        mode=mode,
        trigger=trigger,
        retry_of=retry_of,
        snapshot={
            "project_id": str(branch.project_id),
            "workspace_id": str(branch.project.workspace_id),
            "workspace_slug": branch.project.workspace.slug,
            "repository_id": str(repository.pk),
            "instance_id": str(repository.instance_id),
            "external_id": repository.external_id,
            "binding_revision": revision,
            "source_generation": branch.source_generation,
            "source_event": branch.source_event,
            "target": branch.target,
            "ref": branch.ref,
            "branch_key": branch.branch_key,
            "source_sha": source_sha,
        },
    )


@transaction.atomic
def enqueue_current(
    project,
    target,
    ref,
    provider,
    *,
    trigger="manual",
    retry_of=None,
    event_key=None,
    deletion=False,
    expected_repository=None,
    expected_event=None,
):
    """Persist latest remote branch intent, or a tombstone; return Build or None.

    Automatic event keys are durable dedup keys, scoped to the task group. Deletion
    events never create builds. They reconcile the current incarnation, so a late
    deletion cannot withdraw a recreated branch in the same observed generation.
    A missing branch never becomes a manual build.
    """
    if trigger not in ("auto", "manual", "retry"):
        raise RepositoryError("invalid_prototype_trigger")
    if event_key is not None and (
        trigger != "auto" or not isinstance(event_key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", event_key)
    ):
        raise RepositoryError("invalid_prototype_event")
    if deletion and (trigger != "auto" or not event_key):
        raise RepositoryError("invalid_prototype_event")
    _lock()
    repository, revision, _ = _binding(project)
    if expected_repository and expected_repository != repository.pk:
        raise RepositoryError("binding_changed", 409)
    branch = _group(project, repository, target, ref)
    if event_key:
        event = PrototypeBranchEvent.objects.filter(branch=branch, event_key=event_key).first()
        if event:
            if event.deletion != deletion:
                raise RepositoryError("conflicting_prototype_event", 409)
            return event.build
    previous = None
    if retry_of is not None:
        previous = PrototypeBuild.objects.filter(pk=retry_of, branch=branch, mode="publish", status="failed").first()
        if trigger != "retry" or previous is None:
            raise RepositoryError("invalid_prototype_retry")
    tip = _tip(provider, repository, ref)
    if expected_event is not None and (not tip or tip[2] != expected_event):
        raise RepositoryError("prototype_observation_changed", 409)
    run = None
    _observe(branch, tip)
    if not deletion and tip is not None:
        run = PrototypeBuild.objects.filter(
            branch=branch,
            lifecycle=branch.lifecycle,
            version=branch.version,
            mode="publish",
            status__in=["queued", "running"],
        ).first()
        if run is None:
            run = _create(branch, repository, revision, tip[0], "publish", trigger, previous)
        branch.latest_build = run
        branch.save(update_fields=["latest_build", "updated_at"])
    if event_key:
        PrototypeBranchEvent.objects.create(
            branch=branch, event_key=event_key, deletion=deletion, lifecycle=branch.lifecycle, build=run
        )
    return run


@transaction.atomic
def enqueue_fixed(project, target, ref, source_sha):
    """An independent, non-publishing historical build; never activates a branch."""
    source_sha = sha(source_sha).lower()
    _lock()
    repository, revision, _ = _binding(project)
    branch = _group(project, repository, target, ref)
    return _create(branch, repository, revision, source_sha, "fixed", "fixed")


@transaction.atomic
def claim_next(execution_id, *, worker_container=None):
    """Claim one immutable input for the whole service; never steal a running slot."""
    if not isinstance(execution_id, str) or not 1 <= len(execution_id) <= 255:
        raise RepositoryError("invalid_prototype_execution")
    if worker_container is not None and not re.fullmatch(r"[a-f0-9]{64}", worker_container):
        raise RepositoryError("invalid_prototype_worker")
    _lock()
    if PrototypeBuild.objects.filter(status="running").exists():
        return None
    run = PrototypeBuild.objects.filter(status="queued").order_by("created_at", "id").first()
    if run is None:
        return None
    run.status = "running"
    run.execution_token = uuid.uuid4()
    run.execution_id = execution_id
    if worker_container:
        run.snapshot = {**run.snapshot, "worker_container": worker_container}
    run.started_at = timezone.now()
    run.save(update_fields=["status", "execution_token", "execution_id", "started_at", "snapshot"])
    return run


def _publication_reason(run, branch, provider):
    if run.mode == "fixed":
        return "historical_only"
    try:
        repository, _, _ = _binding(branch.project)
        if repository.pk != branch.repository_id:
            return "binding_changed"
    except RepositoryError:
        return "binding_changed"
    try:
        tip = _tip(provider, repository, branch.ref)
    except RepositoryError:
        return "remote_verification_unavailable"
    try:
        _observe(branch, tip)
    except RepositoryError:
        return "remote_verification_unavailable"
    if branch.deleted:
        return "branch_deleted"
    if (
        branch.lifecycle != run.lifecycle
        or branch.version != run.version
        or branch.source_sha != run.source_sha
        or branch.latest_build_id != run.pk
    ):
        return "stale_branch_version"
    return "published"


@transaction.atomic
def finish_build(run_id, execution_token, *, execution_stopped, archive=None, provider=None, error=None):
    """Fence completion after process exit; atomically archive metadata and publish.

    The trusted worker supplies archive identity/digest only after full verification
    and durable immutable storage. This function does not perform artifact validation
    or terminate processes. For interruption recovery, the operator/worker must first
    confirm the old execution has stopped. No wall-clock lease can release this slot.
    """
    if execution_stopped is not True:
        raise RepositoryError("execution_not_stopped", 409)
    _lock()
    run = PrototypeBuild.objects.select_related("branch__project__workspace").get(pk=run_id)
    if str(run.execution_token) != str(execution_token) or run.execution_token is None:
        raise RepositoryError("execution_token_mismatch", 409)
    if run.status != "running":
        return run
    if error is not None:
        if not isinstance(error, str) or not re.fullmatch(r"[a-z0-9_]{1,80}", error):
            raise RepositoryError("invalid_prototype_failure")
        run.status, run.reason = "failed", error
    else:
        if (
            not isinstance(archive, dict)
            or archive.get("project_id") != str(run.branch.project_id)
            or archive.get("build_id") != str(run.pk)
            or archive.get("source_sha") != run.source_sha
            or not isinstance(archive.get("sha256"), str)
            or not re.fullmatch(r"[a-f0-9]{64}", archive["sha256"])
        ):
            raise RepositoryError("invalid_prototype_archive")
        run.archive_digest = archive["sha256"]
        run.archive_path = f"projects/{run.branch.project_id}/builds/{run.pk}/"
        run.status = "succeeded"
        run.reason = _publication_reason(run, run.branch, provider)
        if run.reason == "published":
            run.published_at = timezone.now()
            run.branch.published_build = run
            run.branch.save(update_fields=["published_build", "updated_at"])
    run.finished_at = timezone.now()
    run.save(update_fields=["status", "reason", "archive_digest", "archive_path", "finished_at", "published_at"])
    return run
