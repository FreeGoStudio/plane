# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

"""Receive GitLab wakeups and resolve immutable build inputs independently."""

from datetime import timedelta
import hashlib
import hmac
import json
import re

from django.conf import settings
from django.db import transaction
from django.http import Http404
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from plane.db.models import PrototypeBranch, PrototypeExecutor, PrototypePush
from .prototype_branches import branch_name
from .prototype_provider import provider_for
from .prototype_queue import enqueue_current
from .repository_bindings import resolve_repository
from .repository_provider import component, sha
from .repository_transport import RepositoryError


class Push(APIView):
    authentication_classes = []
    permission_classes = []

    def post(self, request, repository_id):
        if not settings.PROTOTYPE_ENABLED:
            raise Http404
        row = (
            PrototypeExecutor.objects.filter(repository_id=repository_id, repository__project__deleted_at__isnull=True)
            .select_related("repository__project")
            .first()
        )
        supplied = hashlib.sha256(request.headers.get("X-Gitlab-Token", "").encode()).hexdigest()
        if not row or not hmac.compare_digest(row.hook_digest, supplied):
            raise PermissionDenied()
        try:
            repository, _ = resolve_repository(row.repository.project, "prototype")
        except RepositoryError:
            raise Http404 from None
        if repository.pk != repository_id:
            raise Http404
        data = request.data
        key = request.headers.get("X-Gitlab-Event-UUID", "")
        if (
            not isinstance(data, dict)
            or request.headers.get("X-Gitlab-Event") != "Push Hook"
            or data.get("object_kind") != "push"
            or str(data.get("project_id")) != repository.external_id
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", key)
        ):
            raise ValidationError("Unexpected GitLab event")
        ref = data.get("ref")
        try:
            branch_name(ref)
            before, after = sha(data.get("before")).lower(), sha(data.get("after")).lower()
        except RepositoryError:
            raise ValidationError("Invalid branch or revision") from None
        if len(before) != len(after) or before == after:
            raise ValidationError("Invalid transition")
        event, created = PrototypePush.objects.get_or_create(
            repository=repository, event_key=key, defaults=dict(ref=ref, before=before, after=after)
        )
        if (event.ref, event.before, event.after) != (ref, before, after):
            raise ValidationError("Conflicting delivery")
        return Response({"duplicate": not created}, status=202)


def history(provider, repository, ref):
    """Derive incarnation from GitLab's persisted branch creation, not delivery order."""
    name = branch_name(ref)
    path = f"/projects/{component(repository.external_id)}/events"
    latest = None
    page = 1
    while True:
        events = provider.http.get(path, {"page": page, "per_page": 100, "sort": "desc"})
        if not isinstance(events, list):
            raise RepositoryError("invalid_upstream_response", 502)
        for item in events:
            push = item.get("push_data") or {}
            if push.get("ref_type") != "branch" or push.get("ref") != name:
                continue
            identifier = item.get("id")
            if type(identifier) is not int or identifier <= 0 or str(item.get("project_id")) != repository.external_id:
                raise RepositoryError("invalid_upstream_response", 502)
            if push.get("action") == "removed":
                if not latest:
                    return None
                raise RepositoryError("prototype_lifecycle_evidence_required", 409)
            if not latest:
                latest = (identifier, sha(push.get("commit_to")).lower())
            if push.get("action") == "created":
                return identifier, *latest
        if len(events) < 100:
            raise RepositoryError("prototype_lifecycle_evidence_required", 409)
        page += 1


def observed_state(provider, repository, ref):
    """Bracket a live branch read with matching GitLab project activity snapshots."""
    try:
        initial = history(provider, repository, ref)
        try:
            head = provider.branch(repository, ref)["commit_sha"].lower()
        except RepositoryError as exc:
            if exc.code != "upstream_resource_invisible" or exc.status != 404:
                raise
            head = None
        confirmed = history(provider, repository, ref)
    except RepositoryError as exc:
        if exc.status == 404:
            raise RepositoryError("prototype_history_unavailable", 503) from None
        raise
    if initial != confirmed or head != (initial[2] if initial else None):
        raise RepositoryError("prototype_observation_changed", 409)
    if head is None:
        raise RepositoryError("upstream_resource_invisible", 404)
    return {"ref": ref, "commit_sha": head, "generation": initial[0], "event": initial[1]}


def targets(provider, repository, version):
    try:
        raw = provider.file(repository, version, "project.config.json")
        config = json.loads(raw["content"].lstrip("\ufeff"))
        if raw["commit_sha"] != version or config["projectId"] != str(repository.project_id):
            raise ValueError()
        values = [t["id"] for t in config["targets"]]
        if not values or any(not isinstance(t, str) or not t.strip() or len(t) > 255 for t in values):
            raise ValueError()
        if len(set(values)) != len(values):
            raise ValueError()
        return values
    except (KeyError, TypeError, ValueError):
        raise RepositoryError("invalid_prototype_config", 422) from None


def process(event):
    """Route only to the currently bound project. Superseded deliveries are harmless."""
    project = event.repository.project
    repository, _ = resolve_repository(project, "prototype")
    if repository.pk != event.repository_id or project.deleted_at:
        return "obsolete"
    provider = provider_for(repository)
    deleting = not int(event.after, 16)
    try:
        state = observed_state(provider, repository, event.ref)
    except RepositoryError as exc:
        if exc.code != "upstream_resource_invisible":
            raise
        if not deleting:
            return "obsolete"
        state = None
    if deleting:
        if state:
            return "obsolete"
        names = list(
            PrototypeBranch.objects.filter(
                repository=repository, project=project, ref=event.ref, deleted=False
            ).values_list("target", flat=True)
        )
        key = event.event_key
    else:
        if state["commit_sha"] != event.after:
            return "obsolete"
        names = targets(provider, repository, event.after)
        key = f"push-{state['event']}"
    for name in names:
        enqueue_current(
            project,
            name,
            event.ref,
            provider,
            trigger="auto",
            event_key=key,
            deletion=deleting,
            expected_repository=repository.pk,
            expected_event=state["event"] if state else None,
        )
    return "processed"


@transaction.atomic
def process_next():
    event = (
        PrototypePush.objects.select_for_update(skip_locked=True, of=("self",))
        .filter(status="pending", next_attempt_at__lte=timezone.now())
        .select_related("repository__project")
        .order_by("next_attempt_at", "pk")
        .first()
    )
    if event is None:
        return False
    event.attempts += 1
    try:
        event.status = process(event)
        event.error_code = ""
    except RepositoryError as exc:
        event.error_code = exc.code
        if exc.status == 422 or event.attempts >= 12:
            event.status = "failed"
        else:
            event.next_attempt_at = timezone.now() + timedelta(seconds=min(120, 2**event.attempts))
    event.save()
    return True
