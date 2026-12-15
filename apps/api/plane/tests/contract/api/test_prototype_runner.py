# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

from subprocess import CompletedProcess, TimeoutExpired
from types import SimpleNamespace
from unittest.mock import patch
import uuid

import pytest
from plane.db.models import PrototypeBuild, ProjectRepositoryBinding
from plane.singularity import prototype_runner as runner
from plane.singularity import prototype_queue as queue
from plane.singularity.repository_transport import RepositoryError
from . import test_prototype_queue as queue_fixtures

setup = queue_fixtures.setup
world = queue_fixtures.world

pytestmark = pytest.mark.django_db(transaction=True)


def test_daemon_error_never_counts_as_missing_executor():
    with patch.object(runner.subprocess, "run", return_value=CompletedProcess([], 1, b"", b"daemon down")):
        with pytest.raises(RepositoryError, match="prototype_executor_unavailable"):
            runner.container_state("test-worker")


def test_build_container_has_no_control_credentials_or_socket():
    run = SimpleNamespace(pk=uuid.uuid4(), execution_token=uuid.uuid4())
    args = runner.docker_arguments(run, "/trusted/work", "/trusted/cache", "runner:test")
    assert "--include=dev" in args[-1]
    assert "--privileged" not in args and "/var/run/docker.sock" not in " ".join(args)
    assert [args[i + 1] for i, value in enumerate(args) if value == "--env"] == ["CI=1"]
    assert "GIT_CONFIG" not in " ".join(args) and "HATCHET" not in " ".join(args)


@pytest.fixture
def worker_environment(monkeypatch, tmp_path):
    for key, value in {
        "HOSTNAME": "a" * 12,
        "PROTOTYPE_WORK_ROOT": str(tmp_path),
        "PROTOTYPE_DOCKER_WORK_ROOT": "/host/work",
        "PROTOTYPE_DOCKER_CACHE_ROOT": "/host/cache",
        "PROTOTYPE_RUNNER_IMAGE": "runner:test",
        "PROTOTYPE_VALIDATOR_IMAGE": "validator:test",
    }.items():
        monkeypatch.setenv(key, value)
    return tmp_path


def test_worker_identity_is_durable_in_same_claim_transaction(setup):
    run = queue.enqueue_fixed(setup[0], "kiosk", "refs/heads/main", "a" * 40)
    queue.claim_next("hatchet-run", worker_container="c" * 64)
    run.refresh_from_db()
    assert run.snapshot["worker_container"] == "c" * 64
    assert run.execution_id == "hatchet-run"


def test_timeout_stops_child_before_releasing_claim(setup, worker_environment):
    run = queue.enqueue_fixed(setup[0], "kiosk", "refs/heads/main", "a" * 40)
    order = []
    real_finish = runner.finish_build

    def stopped(row):
        row.refresh_from_db()
        assert row.status == "running"
        order.append("stopped")

    def finish(*args, **kwargs):
        assert order == ["stopped"]
        assert not (worker_environment / str(run.pk)).exists()
        return real_finish(*args, **kwargs)

    with (
        patch.object(runner, "container_state", return_value={"Id": "c" * 64, "State": {"Running": True}}),
        patch.object(runner, "provider_for"),
        patch.object(runner, "git_checkout"),
        patch.object(runner, "stop_build", side_effect=stopped),
        patch.object(runner, "finish_build", side_effect=finish),
        patch.object(runner.subprocess, "run", side_effect=[TimeoutExpired("docker", 1), CompletedProcess([], 0)]),
    ):
        result = runner.execute_next("real-hatchet-id")
    run.refresh_from_db()
    assert result["status"] == "failed" and run.reason == "prototype_build_timeout"
    assert not (worker_environment / str(run.pk)).exists()


def test_unknown_stop_retains_global_claim_and_work(setup, worker_environment):
    run = queue.enqueue_fixed(setup[0], "kiosk", "refs/heads/main", "a" * 40)
    with (
        patch.object(runner, "container_state", return_value={"Id": "c" * 64, "State": {"Running": True}}),
        patch.object(runner, "provider_for"),
        patch.object(runner, "git_checkout"),
        patch.object(runner, "stop_build", side_effect=RepositoryError("execution_not_stopped")),
        patch.object(runner.subprocess, "run", side_effect=TimeoutExpired("docker", 1)),
    ):
        result = runner.execute_next("hatchet-id")
    assert result["status"] == "running"
    assert PrototypeBuild.objects.get(pk=run.pk).reason == "execution_stop_unconfirmed"
    assert queue.claim_next("second-worker") is None
    assert (worker_environment / str(run.pk)).exists()


def test_recovery_requires_worker_stopped_before_any_child_cleanup(setup, worker_environment):
    queue.enqueue_fixed(setup[0], "kiosk", "refs/heads/main", "a" * 40)
    run = queue.claim_next("hatchet-id", worker_container="c" * 64)
    with (
        patch.object(runner, "container_state", return_value={"State": {"Running": True}}),
        patch.object(runner, "stop_build") as stop,
    ):
        with pytest.raises(RepositoryError, match="prototype_worker_still_running"):
            runner.recover_stopped(run)
        stop.assert_not_called()
    with (
        patch.object(runner, "container_state", return_value=None),
        patch.object(runner, "stop_build") as stop,
        patch.object(runner.subprocess, "run", return_value=CompletedProcess([], 0)),
    ):
        result = runner.recover_stopped(run)
    assert result.status == "failed" and result.reason == "prototype_worker_interrupted"
    stop.assert_called_once()


@pytest.mark.parametrize("document_binding_changed", [False, True])
def test_browser_verification_failure_prevents_archive(setup, worker_environment, document_binding_changed):
    queue.enqueue_fixed(setup[0], "kiosk", "refs/heads/main", "a" * 40)
    if document_binding_changed:
        ProjectRepositoryBinding.objects.filter(project=setup[0]).update(revision=99)
    with (
        patch.object(runner, "container_state", return_value={"Id": "c" * 64, "State": {"Running": True}}),
        patch.object(runner, "provider_for"),
        patch.object(runner, "git_checkout"),
        patch.object(runner, "stop_build"),
        patch.object(
            runner, "verify_browser", create=True, side_effect=RepositoryError("prototype_browser_failed", 422)
        ) as verify,
        patch.object(runner, "archive_build") as archive,
        patch.object(runner.subprocess, "run", return_value=CompletedProcess([], 0)),
    ):
        result = runner.execute_next("hatchet-id")
    assert result["status"] == "failed" and result["reason"] == "prototype_browser_failed"
    verify.assert_called_once()
    archive.assert_not_called()

def test_worker_volume_is_scoped_to_claim():
    assert runner.mount("volume:work/abc/repository", "/workspace") == (
        "type=volume,source=work,volume-subpath=abc/repository,target=/workspace"
    )
    assert runner.mount("volume:cache", "/root/.npm") == "type=volume,source=cache,target=/root/.npm"

