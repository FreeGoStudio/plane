# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

"""Operator-provisioned read-only identity, scoped to the exact bound repository."""

import json
import os
from pathlib import Path
from .repository_provider import RepositoryProvider
from .repository_transport import RepositoryError


def provider_for(repository):
    if not repository.enabled or not repository.instance.enabled or repository.purpose != "prototype":
        raise RepositoryError("prototype_repository_unavailable", 409)
    from django.utils import timezone
    from plane.db.models import PrototypeExecutor
    from .document_executor import unseal
    from .vault import VaultError

    row = PrototypeExecutor.objects.filter(repository=repository).first()
    if row:
        if not row.expires_at or row.expires_at <= timezone.now().date():
            raise RepositoryError("prototype_service_identity_unavailable", 503)
        try:
            provider = RepositoryProvider(repository.instance, unseal(row))
        except VaultError:
            raise RepositoryError("prototype_service_identity_unavailable", 503) from None
        if provider.actor()[0] != row.actor_id:
            raise RepositoryError("prototype_service_identity_changed", 403)
        provider.metadata(repository.external_id)
        return provider
    try:
        config = json.loads(Path(os.environ["PROTOTYPE_IDENTITIES_FILE"]).read_text(encoding="utf-8-sig"))
        identity = config[str(repository.pk)]
        if (
            str(identity["instance_id"]) != str(repository.instance_id)
            or str(identity["external_id"]) != repository.external_id
        ):
            raise ValueError()
        token = Path(identity["token_file"]).read_text(encoding="utf-8-sig").strip()
        if not token:
            raise ValueError()
    except (KeyError, TypeError, ValueError, OSError):
        raise RepositoryError("prototype_service_identity_unavailable", 503) from None
    provider = RepositoryProvider(repository.instance, token)
    actor, _ = provider.actor()
    if actor != str(identity["actor_id"]):
        raise RepositoryError("prototype_service_identity_changed", 403)
    provider.metadata(repository.external_id)
    return provider
