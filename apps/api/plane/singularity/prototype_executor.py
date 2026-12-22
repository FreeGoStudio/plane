# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

"""Provision project-scoped readers and push subscriptions on the company GitLab."""

from datetime import date, timedelta
import hashlib
import os
import secrets
import uuid

from django.conf import settings
from django.utils import timezone

from plane.db.models import ProjectRepositoryBinding, PrototypeExecutor
from .company import CompanyError
from .document_executor import cleanup, seal
from .repository_managed import issuance_lock
from .repository_provider import RepositoryProvider, component
from .repository_transport import RepositoryError
from .vault import VaultError


def ensure_reader(client, row, root):
    """Recover incomplete issuance, rotate before expiry and verify project identity."""
    cleanup(row, client, root)
    today = timezone.now().date()
    if row.token_id and row.expires_at and row.expires_at > today + timedelta(days=7):
        try:
            token = client.call("GET", f"{root}/{row.token_id}")
            if token["active"] and not token["revoked"] and row.encrypted_material:
                return
        except CompanyError as exc:
            if str(exc) != "company_http_404":
                raise
    row.issuance_name = "Plane prototype reader " + uuid.uuid4().hex
    row.save(update_fields=["issuance_name", "updated_at"])
    remote = client.call(
        "POST",
        root,
        json={
            "name": row.issuance_name,
            "scopes": ["read_api", "read_repository"],
            "access_level": 20,
            "expires_at": (today + timedelta(days=90)).isoformat(),
        },
    )
    provider = RepositoryProvider(row.repository.instance, remote["token"])
    if provider.actor()[0] != str(remote["user_id"]):
        raise RepositoryError("prototype_reader_mismatch", 409)
    provider.metadata(row.repository.external_id)
    seal(row, remote["token"])
    if row.token_id:
        row.retired_tokens = [*row.retired_tokens, row.token_id]
    row.actor_id = str(remote["user_id"])
    row.token_id = remote["id"]
    row.expires_at = date.fromisoformat(remote["expires_at"])
    row.issuance_name = ""
    row.save()
    cleanup(row, client, root)


def ensure_hook(client, row, root, url):
    """Own only the exact per-binding URL. Recover a lost hook-create response."""
    page = 1
    while True:
        hooks = client.call("GET", root, params={"page": page, "per_page": 100})
        hook = next((h for h in hooks if h["url"] == url), None)
        if hook or len(hooks) < 100:
            break
        page += 1
    if (
        hook
        and hook["id"] == row.hook_id
        and hook["push_events"]
        and row.hook_digest
        and not hook.get("push_events_branch_filter")
        and hook.get("alert_status", "executable") == "executable"
    ):
        return
    secret = secrets.token_hex(32)
    options = {
        "url": url,
        "token": secret,
        "push_events": True,
        "push_events_branch_filter": "",
        "enable_ssl_verification": True,
    }
    result = client.call("PUT" if hook else "POST", f"{root}/{hook['id']}" if hook else root, json=options)
    if result["url"] != url or not result["push_events"]:
        raise CompanyError("prototype_hook_not_enabled")
    row.hook_digest = hashlib.sha256(secret.encode()).hexdigest()
    row.hook_id = result["id"]
    row.save()


def maintain_prototype_executors(client):
    """Subscribe both existing and newly bound projects, never scan their branches."""
    base = os.getenv("PROTOTYPE_PUSH_BASE_URL", "").rstrip("/")
    if not base:
        return
    bindings = ProjectRepositoryBinding.objects.filter(
        project__deleted_at__isnull=True,
        prototype_repository__enabled=True,
        prototype_repository__purpose="prototype",
        prototype_repository__instance__company_primary=True,
        prototype_repository__instance__provider="gitlab",
        prototype_repository__instance__enabled=True,
    ).select_related("prototype_repository__instance")
    for binding in bindings:
        repo = binding.prototype_repository
        if (
            repo.project_id != binding.project_id
            or repo.instance.api_url.rstrip("/") != settings.SINGULARITY_COMPANY_URL.rstrip("/") + "/api/v4"
        ):
            continue
        with issuance_lock("prototype-executor:" + str(repo.pk)) as acquired:
            if not acquired:
                continue
            row, _ = PrototypeExecutor.objects.get_or_create(repository=repo)
            if row.next_check_at > timezone.now():
                continue
            root = "projects/" + component(repo.external_id)
            try:
                ensure_reader(client, row, root + "/access_tokens")
                ensure_hook(client, row, root + "/hooks", f"{base}/push/{repo.pk}/")
                row.status, row.error_code = "ready", ""
                row.next_check_at = timezone.now() + timedelta(hours=1)
                row.save()
            except (CompanyError, RepositoryError, VaultError, ValueError, KeyError, TypeError) as exc:
                code = str(exc) if isinstance(exc, CompanyError) else getattr(exc, "code", "prototype_provision_failed")
                PrototypeExecutor.objects.filter(pk=repo.pk).update(
                    status="error", error_code=code, next_check_at=timezone.now() + timedelta(minutes=1)
                )
