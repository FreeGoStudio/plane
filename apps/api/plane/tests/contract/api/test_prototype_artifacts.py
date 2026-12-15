# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

import json
from types import SimpleNamespace
import uuid

import pytest

from plane.singularity.prototype_artifacts import archive_build, read_manifest, read_asset
from plane.singularity.repository_transport import RepositoryError


@pytest.fixture
def artifact(tmp_path, settings):
    settings.PROTOTYPE_ARTIFACT_ROOT = str(tmp_path / "archives")
    source = tmp_path / "source"
    source.mkdir()
    project = uuid.uuid4()
    run = SimpleNamespace(
        pk=uuid.uuid4(), source_sha="a" * 40, branch=SimpleNamespace(project_id=project, target="kiosk")
    )
    config = {
        "projectId": str(project),
        "targets": [{"id": "kiosk", "output": "app", "storybook": {"output": "stories"}}],
    }
    (source / "project.config.json").write_text(json.dumps(config))
    for directory in ("app", "stories", "packages/prototype-player/dist"):
        (source / directory).mkdir(parents=True)
        (source / directory / "index.html").write_text("<html>preview</html>")
    (source / "stories/index.json").write_text(json.dumps({"entries": {"page--default": {"id": "page--default"}}}))
    (source / "stories/app.js").write_text("console.log('preview')")
    return source, run


def test_archive_is_fixed_complete_and_content_addressed(artifact):
    source, run = artifact
    evidence = archive_build(run, source)
    run.archive_digest = evidence["sha256"]
    manifest = read_manifest(run)
    assert manifest["project_id"] == str(run.branch.project_id)
    assert manifest["source_sha"] == run.source_sha
    assert manifest["entry"] == "stories/index.html"
    (source / "stories/app.js").write_text("changed")
    assert read_asset(run, "stories/app.js")[0] == b"console.log('preview')"
    with pytest.raises(RepositoryError, match="prototype_archive_exists"):
        archive_build(run, source)


@pytest.mark.parametrize(
    "path",
    [
        "../project.config.json",
        "/etc/passwd",
        "stories/../../x",
        "stories\\app.js",
        "stories//app.js",
        "stories/./app.js",
        "stories/app.js:other",
        "stories/%2e%2e/x",
    ],
)
def test_resource_paths_cannot_escape_or_alias(artifact, path):
    source, run = artifact
    run.archive_digest = archive_build(run, source)["sha256"]
    with pytest.raises(RepositoryError):
        read_asset(run, path)


def test_wrong_project_and_missing_story_index_rejected(artifact):
    source, run = artifact
    config = json.loads((source / "project.config.json").read_text())
    config["projectId"] = str(uuid.uuid4())
    (source / "project.config.json").write_text(json.dumps(config))
    with pytest.raises(RepositoryError, match="prototype_project_mismatch"):
        archive_build(run, source)
    config["projectId"] = str(run.branch.project_id)
    (source / "project.config.json").write_text(json.dumps(config))
    (source / "stories/index.json").unlink()
    with pytest.raises(RepositoryError):
        archive_build(run, source)


def test_symlinks_are_not_archived(artifact, tmp_path):
    source, run = artifact
    outside = tmp_path / "private"
    outside.write_text("not a build artifact")
    (source / "stories/private.txt").symlink_to(outside)
    with pytest.raises(RepositoryError):
        archive_build(run, source)


def test_archive_corruption_is_not_served(artifact, settings):
    from pathlib import Path

    source, run = artifact
    run.archive_digest = archive_build(run, source)["sha256"]
    file = (
        Path(settings.PROTOTYPE_ARTIFACT_ROOT)
        / "projects"
        / str(run.branch.project_id)
        / "builds"
        / str(run.pk)
        / "files/stories/app.js"
    )
    file.write_text("tampered")
    with pytest.raises(RepositoryError, match="prototype_artifact_corrupt"):
        read_asset(run, "stories/app.js")
