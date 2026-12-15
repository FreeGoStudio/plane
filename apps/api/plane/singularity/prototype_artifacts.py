# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

"""Immutable build storage. Only the trusted worker writes; HTTP readers authorize first."""

import hashlib
import json
import mimetypes
import os
from pathlib import Path
import shutil
import stat
import tempfile

from django.conf import settings
from .repository_transport import RepositoryError


def safe_asset(value):
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 2048
        or any(c in value for c in ("\\", ":", "%", "?", "#"))
        or any(ord(c) < 32 for c in value)
        or any(p in ("", ".", "..") for p in value.split("/"))
    ):
        raise RepositoryError("invalid_prototype_path", 404)
    return value


def checked_file(root, relative):
    path = Path(root)
    for part in safe_asset(relative).split("/"):
        path /= part
        if path.is_symlink():
            raise RepositoryError("invalid_prototype_path", 404)
    if not path.is_file() or not stat.S_ISREG(path.stat().st_mode):
        raise RepositoryError("prototype_artifact_missing", 404)
    return path


def archive_directory(run):
    root = getattr(settings, "PROTOTYPE_ARTIFACT_ROOT", "")
    if not root:
        raise RepositoryError("prototype_storage_unconfigured", 503)
    return Path(root) / "projects" / str(run.branch.project_id) / "builds" / str(run.pk)


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def archive_build(run, source):
    """Seal the complete declared outputs after the execution has stopped.

    Source identity is checked against the build snapshot. This file-level check
    complements, and does not claim to replace, browser validation by the worker.
    """
    source = Path(source)
    try:
        config = json.loads(checked_file(source, "project.config.json").read_text(encoding="utf-8-sig"))
        if config.get("projectId") != str(run.branch.project_id):
            raise RepositoryError("prototype_project_mismatch", 409)
        targets = config["targets"]
        selected = [t for t in targets if t["id"] == run.branch.target]
        if len(selected) != 1:
            raise RepositoryError("invalid_prototype_target", 409)
        outputs = {"packages/prototype-player/dist"}
        for target in targets:
            outputs.update((safe_asset(target["output"]), safe_asset(target["storybook"]["output"])))
            checked_file(source, target["output"] + "/index.html")
            checked_file(source, target["storybook"]["output"] + "/index.html")
            index = json.loads(checked_file(source, target["storybook"]["output"] + "/index.json").read_text())
            if not isinstance(index.get("entries"), dict) or not index["entries"]:
                raise RepositoryError("invalid_prototype_index", 409)
        entry = selected[0]["storybook"]["output"] + "/index.html"
    except (KeyError, TypeError, ValueError, OSError):
        raise RepositoryError("invalid_prototype_outputs", 409) from None
    final = archive_directory(run)
    final.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive persistent reservation also prevents replacing an existing empty
    # directory. A failed archive is retried as a NEW build, preserving evidence.
    reservation = final.parent / (str(run.pk) + ".reserved")
    try:
        descriptor = os.open(reservation, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise RepositoryError("prototype_archive_exists", 409) from None
    os.close(descriptor)
    if final.exists():
        raise RepositoryError("prototype_archive_exists", 409)
    stage = Path(tempfile.mkdtemp(prefix=".archive-", dir=final.parent))
    files = {}
    try:
        for output in sorted(outputs):
            directory = source / output
            checked_file(source, output + "/index.html") if output != "packages/prototype-player/dist" else None
            if not directory.is_dir() or directory.is_symlink():
                raise RepositoryError("invalid_prototype_outputs", 409)
            for item in sorted(directory.rglob("*")):
                if item.is_symlink():
                    raise RepositoryError("invalid_prototype_path", 409)
                if item.is_dir():
                    continue
                relative = item.relative_to(source).as_posix()
                if relative in files:
                    continue
                raw = checked_file(source, relative).read_bytes()
                destination = stage / "files" / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                with destination.open("xb") as handle:
                    handle.write(raw)
                    handle.flush()
                    os.fsync(handle.fileno())
                files[relative] = {"sha256": hashlib.sha256(raw).hexdigest(), "size": len(raw)}
        if not any(p.startswith("packages/prototype-player/dist/") for p in files):
            raise RepositoryError("invalid_prototype_outputs", 409)
        manifest = {
            "project_id": str(run.branch.project_id),
            "build_id": str(run.pk),
            "source_sha": run.source_sha,
            "target": run.branch.target,
            "entry": entry,
            "app": selected[0]["output"] + "/index.html",
            "files": files,
        }
        payload = encode(manifest)
        with (stage / "manifest.json").open("xb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if os.name != "nt":
            for directory in [p for p in stage.rglob("*") if p.is_dir()] + [stage]:
                descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
        os.rename(stage, final)
        if os.name != "nt":
            descriptor = os.open(final.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        return {
            **{k: manifest[k] for k in ("project_id", "build_id", "source_sha")},
            "sha256": hashlib.sha256(payload).hexdigest(),
        }
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def read_manifest(run):
    try:
        raw = checked_file(archive_directory(run), "manifest.json").read_bytes()
        if hashlib.sha256(raw).hexdigest() != run.archive_digest:
            raise ValueError()
        result = json.loads(raw)
        if (
            result["project_id"] != str(run.branch.project_id)
            or result["build_id"] != str(run.pk)
            or result["source_sha"] != run.source_sha
            or result["target"] != run.branch.target
            or result["entry"] not in result["files"]
        ):
            raise ValueError()
        return result
    except (KeyError, TypeError, ValueError, OSError):
        raise RepositoryError("prototype_artifact_corrupt", 503) from None


def read_asset(run, path):
    safe_asset(path)
    manifest = read_manifest(run)
    entry = manifest["files"].get(path)
    if entry is None:
        raise RepositoryError("prototype_artifact_missing", 404)
    raw = checked_file(archive_directory(run) / "files", path).read_bytes()
    if len(raw) != entry["size"] or hashlib.sha256(raw).hexdigest() != entry["sha256"]:
        raise RepositoryError("prototype_artifact_corrupt", 503)
    mime = {".js": "text/javascript", ".mjs": "text/javascript", ".css": "text/css", ".json": "application/json"}.get(
        Path(path).suffix.lower(), mimetypes.guess_type(path)[0] or "application/octet-stream"
    )
    return raw, mime
