# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

"""Canonical branch references and injective, single-segment preview keys."""

import base64
import binascii
import re

from .repository_transport import RepositoryError

PREFIX = "refs/heads/"
ENCODED = "b~"  # '~' is forbidden in Git refs, so no readable name can collide.


def branch_name(ref):
    if not isinstance(ref, str) or not ref.startswith(PREFIX):
        raise RepositoryError("invalid_branch_ref")
    name = ref[len(PREFIX) :]
    if (
        not name
        or name.endswith(".")
        or ".." in name
        or "@{" in name
        or any(ord(c) <= 32 or ord(c) == 127 or c in "~^:?*[\\" for c in name)
        or any(not part or part.startswith(".") or part.endswith(".lock") for part in name.split("/"))
    ):
        raise RepositoryError("invalid_branch_ref")
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        raise RepositoryError("invalid_branch_ref") from None
    return name


def branch_key(ref):
    name = branch_name(ref)
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
        return name
    return ENCODED + base64.urlsafe_b64encode(name.encode("utf-8")).decode("ascii").rstrip("=")


def branch_ref(key):
    if not isinstance(key, str) or not key:
        raise RepositoryError("invalid_branch_key")
    name = key
    if key.startswith(ENCODED):
        payload = key[len(ENCODED) :]
        if not re.fullmatch(r"[A-Za-z0-9_-]+", payload):
            raise RepositoryError("invalid_branch_key")
        try:
            name = base64.b64decode(payload + "=" * (-len(payload) % 4), altchars=b"-_", validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError):
            raise RepositoryError("invalid_branch_key") from None
    ref = PREFIX + name
    if branch_key(ref) != key:
        raise RepositoryError("invalid_branch_key")
    return ref
