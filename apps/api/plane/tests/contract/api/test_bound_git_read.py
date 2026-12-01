"""Exercise the Django read proxy with a real Git client, upload-pack and scoped fake GitLab."""

import base64
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from subprocess import run
from threading import Thread
from datetime import timedelta
from django.utils import timezone
from django.test import Client
from plane.db.models import Delegation, DelegationToken
from plane.singularity.oauth import digest
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from plane.db.models import CompanyAccount, ManagedGitReadConnection, ProjectMember, ProjectRepositoryBinding
from plane.singularity.repository_managed import process_connection
from . import test_repository_managed as fixtures
from .test_repository_api import endpoint

world = fixtures.world
managed = fixtures.managed

pytestmark = pytest.mark.django_db(transaction=True)


def test_clone_fetch_and_denials(world, managed, live_server, tmp_path, settings):
    alice, _, repo, *_ = world
    fake, api = managed
    repo.purpose = "prototype"
    repo.save()
    ProjectRepositoryBinding.objects.create(project=repo.project, prototype_repository=repo)
    source = tmp_path / "source"
    run(["git", "init", "-q", "-b", "main", str(source)], check=True)
    run(
        [
            "git",
            "-C",
            str(source),
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "-qm",
            "fixture",
            "--allow-empty",
        ],
        check=True,
    )
    upstream_reads = []
    denied = False

    class GitLab(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            route = urlsplit(self.path)
            if route.path == "/api/v4/projects/1":
                assert self.headers["Authorization"] == "Bearer private-1"
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"id": 1, "path_with_namespace": repo.path}).encode())
                return
            assert route.path == "/team/source.git/info/refs"
            self.git(advertise=True)

        def do_POST(self):
            assert self.path == "/team/source.git/git-upload-pack"
            self.git(advertise=False)

        def git(self, advertise):
            assert self.headers["Authorization"] == "Basic " + base64.b64encode(b"oauth2:private-2").decode()
            if denied:
                self.send_error(403)
                return
            args = ["git", "upload-pack", "--stateless-rpc"]
            if advertise:
                args.append("--advertise-refs")
            env = dict(os.environ, GIT_PROTOCOL=self.headers.get("Git-Protocol", ""))
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            data = run(args + [str(source / ".git")], input=body, capture_output=True, check=True, env=env).stdout
            if advertise and not env["GIT_PROTOCOL"]:
                data = b"001e# service=git-upload-pack\n0000" + data
            self.send_response(200)
            self.send_header(
                "Content-Type", "application/x-git-upload-pack-" + ("advertisement" if advertise else "result")
            )
            self.end_headers()
            self.wfile.write(data)
            upstream_reads.append(advertise)

    with ThreadingHTTPServer(("127.0.0.1", 0), GitLab) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        fake.base = settings.SINGULARITY_COMPANY_URL = f"http://127.0.0.1:{server.server_port}"
        repo.instance.api_url = fake.base + "/api/v4"
        repo.instance.allow_http = True
        repo.instance.allowed_networks = ["127.0.0.1/32"]
        repo.instance.save()
        CompanyAccount.objects.filter(user=alice).update(instance_url=fake.base)
        process_connection(api.pk, fake)
        git = ManagedGitReadConnection.objects.create(owner=alice, instance=repo.instance, external_actor_id="42")
        fake.expected_scope = "read_repository"
        process_connection(git.pk, fake, ManagedGitReadConnection)
        url = live_server.url + endpoint(repo).replace("repositories/", f"git/prototype/{repo.pk}.git")
        dest = tmp_path / "clone"

        def client(*args):
            return run(
                ["git", "-c", "credential.helper=", "--config-env=http.extraHeader=TEST_GIT_AUTH", *args],
                capture_output=True,
                env=dict(os.environ, GIT_TERMINAL_PROMPT="0", TEST_GIT_AUTH="Authorization: Bearer " + delegated),
                timeout=25,
            )

        settings.SINGULARITY_ENABLED = True
        settings.SINGULARITY_GATEWAY_SECRET = "isolated-git-read-fixture"
        grant = Delegation.objects.create(user=alice, client_id="singularity-codex", scopes="repositories:read")
        expiry = timezone.now() + timedelta(minutes=4)
        DelegationToken.objects.create(
            digest=digest("git-fixture"),
            refresh_digest=digest("git-fixture-refresh"),
            grant=grant,
            audience="gateway",
            scopes=grant.scopes,
            expires_at=expiry,
            refresh_expires_at=expiry,
        )
        exchange = Client().post(
            "/auth/singularity/exchange/",
            {"subject_token": "git-fixture"},
            HTTP_X_GATEWAY_SECRET=settings.SINGULARITY_GATEWAY_SECRET,
        )
        assert exchange.status_code == 200
        delegated = exchange.json()["access_token"]
        result = client("clone", url, str(dest))
        assert result.returncode == 0, result.stderr
        assert (
            client("-C", str(dest), "rev-parse", "HEAD").stdout == client("-C", str(source), "rev-parse", "HEAD").stdout
        )
        assert client("-C", str(dest), "fetch", "origin").returncode == 0
        assert True in upstream_reads and False in upstream_reads
        assert b"private-" not in (dest / ".git/config").read_bytes()
        assert client("ls-remote", url.replace(str(repo.pk), str(uuid4()))).returncode != 0
        denied = True
        assert client("ls-remote", url).returncode != 0
        denied = False
        ProjectMember.objects.filter(project=repo.project, member=alice).delete()
        assert client("ls-remote", url).returncode != 0
        server.shutdown()
