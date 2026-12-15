# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

"""One durable claim, isolated fixed-SHA build, archive, then fenced completion."""

import base64
import ipaddress
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import time
from urllib.parse import quote

from plane.db.models import PrototypeBuild
from .prototype_artifacts import archive_build
from .prototype_provider import provider_for
from .prototype_queue import claim_next, finish_build
from .repository_bindings import resolve_repository
from .repository_transport import RepositoryError, validate_instance


def container_state(name):
    """None means confirmed absent; errors are not evidence of process exit."""
    listing = (
        subprocess.run(
            ["docker", "ps", "-a", "--filter", "id=" + name, "--format", "{{.ID}}"], capture_output=True, timeout=30
        )
        if len(name) in (12, 64) and all(c in "0123456789abcdef" for c in name)
        else subprocess.run(
            ["docker", "ps", "-a", "--filter", f"name=^/{name}$", "--format", "{{.ID}}"],
            capture_output=True,
            timeout=30,
        )
    )
    if listing.returncode:
        raise RepositoryError("prototype_executor_unavailable", 503)
    if not listing.stdout.strip():
        return None
    result = subprocess.run(["docker", "inspect", name], capture_output=True, timeout=30)
    if result.returncode:
        raise RepositoryError("prototype_execution_state_unknown", 503)
    try:
        return json.loads(result.stdout)[0]
    except (ValueError, KeyError, IndexError):
        raise RepositoryError("prototype_execution_state_unknown", 503) from None


def build_container(run):
    return "plane-prototype-" + str(run.pk) + "-" + str(run.execution_token)


def stop_build(run):
    name = build_container(run)
    current = container_state(name)
    if current is not None:
        if current["Config"].get("Labels", {}).get("plane.prototype.build") != str(run.pk):
            raise RepositoryError("prototype_execution_identity_mismatch", 409)
        subprocess.run(["docker", "stop", "--time", "10", name], capture_output=True, timeout=30)
        current = container_state(name)
        if current is not None and current["State"]["Running"]:
            raise RepositoryError("execution_not_stopped", 409)
    return True


def git_checkout(repository, provider, run, directory, deadline):
    url, networks = validate_instance(repository.instance)
    port = url.port or (443 if url.scheme == "https" else 80)
    addresses = list(
        dict.fromkeys(row[4][0] for row in socket.getaddrinfo(url.hostname, port, type=socket.SOCK_STREAM))
    )
    if not addresses or any(
        not ipaddress.ip_address(x).is_global and not any(ipaddress.ip_address(x) in network for network in networks)
        for x in addresses
    ):
        raise RepositoryError("repository_address_not_allowed", 403)
    origin = (
        f"{url.scheme}://{url.netloc}"
        + url.path.removesuffix("/api/v4").rstrip("/")
        + "/"
        + quote(repository.path, safe="/")
        + ".git"
    )
    config = {
        "http.extraHeader": "Authorization: Basic "
        + base64.b64encode(("oauth2:" + provider.http.token).encode()).decode(),
        "http.followRedirects": "false",
        "http.curloptResolve": f"{url.hostname}:{port}:{addresses[0]}",
        "core.hooksPath": "/dev/null",
        "protocol.file.allow": "never",
        "submodule.recurse": "false",
    }
    if repository.instance.ca_file:
        config["http.sslCAInfo"] = repository.instance.ca_file
    env = {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_COUNT": str(len(config)),
    }
    for index, (key, value) in enumerate(config.items()):
        env[f"GIT_CONFIG_KEY_{index}"], env[f"GIT_CONFIG_VALUE_{index}"] = key, value
    for args in (
        ["git", "init", "--quiet"],
        ["git", "fetch", "--depth=1", "--no-tags", "--no-recurse-submodules", origin, run.source_sha],
        ["git", "checkout", "--quiet", "--detach", run.source_sha],
        ["git", "rev-parse", "HEAD"],
    ):
        result = subprocess.run(
            args, cwd=directory, env=env, capture_output=True, timeout=max(1, min(120, deadline - time.monotonic()))
        )
        if result.returncode:
            # Git diagnostics can contain authentication material. Never persist it.
            raise RepositoryError("prototype_checkout_failed", 502)
    if result.stdout.decode().strip().lower() != run.source_sha:
        raise RepositoryError("prototype_checkout_mismatch", 409)


def mount(source, target):
    if source.startswith("volume:"):
        name, _, sub = source[7:].partition("/")
        part = ",volume-subpath=" + sub if sub else ""
        return f"type=volume,source={name}{part},target={target}"
    return f"type=bind,source={source},target={target}"


def docker_arguments(run, host_directory, cache, image):
    return [
        "docker",
        "run",
        "--init",
        "--name",
        build_container(run),
        "--label",
        "plane.prototype.build=" + str(run.pk),
        "--cpus",
        "2",
        "--memory",
        "3g",
        "--pids-limit",
        "512",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--mount",
        mount(host_directory, "/workspace"),
        "--mount",
        mount(cache, "/root/.npm"),
        "--workdir",
        "/workspace",
        "--env",
        "CI=1",
        "--entrypoint",
        "sh",
        image,
        "-lc",
        "npm ci --include=dev --no-audit --no-fund && npm run build",
    ]


def verify_browser(run, host_source, log_path, deadline):
    # Reuse the same fenced child name only after the build container has stopped.
    removed = subprocess.run(["docker", "rm", build_container(run)], capture_output=True, timeout=30)
    if removed.returncode:
        raise RepositoryError("prototype_execution_cleanup_failed", 503)
    args = [
        "docker",
        "run",
        "--init",
        "--name",
        build_container(run),
        "--label",
        "plane.prototype.build=" + str(run.pk),
        "--network",
        "none",
        "--read-only",
        "--tmpfs",
        "/tmp:rw,size=512m",
        "--shm-size",
        "256m",
        "--cpus",
        "2",
        "--memory",
        "2g",
        "--pids-limit",
        "512",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--env",
        "HOME=/tmp",
        "--workdir",
        "/tmp",
        "--mount",
        mount(host_source, "/workspace") + ",readonly",
        os.environ["PROTOTYPE_VALIDATOR_IMAGE"],
        "/workspace",
    ]
    with log_path.open("ab") as output:
        result = subprocess.run(
            args, stdout=output, stderr=subprocess.STDOUT, timeout=max(1, deadline - time.monotonic())
        )
    if result.returncode:
        raise RepositoryError("prototype_browser_failed", 422)
    stop_build(run)


def execute_next(execution_id):
    """A duplicate Hatchet wakeup can claim no more than the global queue allows."""
    worker = os.environ.get("HOSTNAME", "")
    state = container_state(worker) if worker else None
    if state is None or not state["State"]["Running"]:
        raise RepositoryError("prototype_worker_identity_required", 503)
    required = (
        "PROTOTYPE_WORK_ROOT",
        "PROTOTYPE_DOCKER_WORK_ROOT",
        "PROTOTYPE_DOCKER_CACHE_ROOT",
        "PROTOTYPE_RUNNER_IMAGE",
        "PROTOTYPE_VALIDATOR_IMAGE",
    )
    if any(not os.environ.get(key) for key in required):
        raise RepositoryError("prototype_worker_unconfigured", 503)
    root = Path(os.environ["PROTOTYPE_WORK_ROOT"])
    logs = root / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    run = claim_next(str(execution_id), worker_container=state["Id"])
    if run is None:
        return {"claimed": False}
    work = root / str(run.pk)
    source = work / "repository"
    error, archive, provider = None, None, None
    try:
        repository, _ = resolve_repository(run.branch.project, "prototype")
        if str(repository.pk) != run.snapshot["repository_id"]:
            raise RepositoryError("binding_changed", 409)
        if run.snapshot.get("requested_by"):
            from plane.db.models import User
            from .vault import selected_credential
            from .wbs import require_member
            from .repository_provider import RepositoryProvider

            actor = User.objects.get(pk=run.snapshot["requested_by"])
            require_member(actor, run.branch.project, write=True)
            _, token = selected_credential(actor, repository)
            provider = RepositoryProvider(repository.instance, token)
        else:
            provider = provider_for(repository)
        source.mkdir(parents=True, exist_ok=False)
        deadline = time.monotonic() + int(os.environ.get("PROTOTYPE_BUILD_TIMEOUT_SECONDS", "1500"))
        git_checkout(repository, provider, run, source, deadline)
        host_source = os.environ["PROTOTYPE_DOCKER_WORK_ROOT"].rstrip("/") + "/" + str(run.pk) + "/repository"
        args = docker_arguments(
            run, host_source, os.environ["PROTOTYPE_DOCKER_CACHE_ROOT"], os.environ["PROTOTYPE_RUNNER_IMAGE"]
        )
        with (logs / (str(run.pk) + ".log")).open("wb") as output:
            result = subprocess.run(
                args, stdout=output, stderr=subprocess.STDOUT, timeout=max(1, deadline - time.monotonic())
            )
        if result.returncode:
            raise RepositoryError("prototype_build_failed", 422)
        stop_build(run)
        verify_browser(run, host_source, logs / (str(run.pk) + ".log"), deadline)
        archive = archive_build(run, source)
    except subprocess.TimeoutExpired:
        error = "prototype_build_timeout"
    except RepositoryError as exc:
        error = exc.code
    except Exception:
        error = "prototype_execution_failed"
    finally:
        try:
            stop_build(run)
        except Exception:
            PrototypeBuild.objects.filter(pk=run.pk, status="running").update(reason="execution_stop_unconfirmed")
            # Keep the claim and directory: a timeout must not free an active slot.
            return {
                "claimed": True,
                "build_id": str(run.pk),
                "status": "running",
                "error": "execution_stop_unconfirmed",
            }
    # Keep the durable claim until workspace cleanup completes. A terminal DB
    # status may cause operators to stop this worker immediately.
    if work.exists():
        shutil.rmtree(work)
    subprocess.run(["docker", "rm", build_container(run)], capture_output=True, timeout=30)
    completed = finish_build(
        run.pk, run.execution_token, execution_stopped=True, archive=archive, provider=provider, error=error
    )
    return {"claimed": True, "build_id": str(run.pk), "status": completed.status, "reason": completed.reason}


def recover_stopped(run):
    """Explicit maintenance only: prove the parent cannot create another child."""
    worker = run.snapshot.get("worker_container")
    if not worker:
        raise RepositoryError("prototype_worker_identity_required", 409)
    state = container_state(worker)
    if state is not None and state["State"]["Running"]:
        raise RepositoryError("prototype_worker_still_running", 409)
    stop_build(run)
    root = os.environ.get("PROTOTYPE_WORK_ROOT")
    if not root:
        raise RepositoryError("prototype_worker_unconfigured", 503)
    work = Path(root) / str(run.pk)
    if work.exists():
        shutil.rmtree(work)
    subprocess.run(["docker", "rm", build_container(run)], capture_output=True, timeout=30)
    return finish_build(run.pk, run.execution_token, execution_stopped=True, error="prototype_worker_interrupted")
