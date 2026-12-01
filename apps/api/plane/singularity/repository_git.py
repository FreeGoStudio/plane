"""Git smart HTTP for the caller's current, explicitly bound company repository."""

import base64
from urllib.parse import quote

from django.http import StreamingHttpResponse
from rest_framework.exceptions import MethodNotAllowed
import urllib3

from .authentication import DelegatedAuthentication
from .repository_api import RepositoryAPI
from .repository_bindings import resolve_repository
from .repository_managed import managed_credential, managed_instance
from .repository_provider import RepositoryProvider
from .repository_transport import RepositoryError, RepositoryTransport
from .vault import unseal


class BoundGitRead(RepositoryAPI):
    authentication_classes = [DelegatedAuthentication]
    http_method_names = ["get", "post"]

    def perform_content_negotiation(self, request, force=False):
        # Successful packets stream directly. Only errors use the normal JSON renderer.
        renderer = self.get_renderers()[0]
        return renderer, renderer.media_type

    def get(self, request, **kwargs):
        if not request.path.endswith("/info/refs") or request.META["QUERY_STRING"] != "service=git-upload-pack":
            raise MethodNotAllowed("GET")
        return self.forward(request, **kwargs)

    def post(self, request, **kwargs):
        if (
            not request.path.endswith("/git-upload-pack")
            or request.META["QUERY_STRING"]
            or request.content_type != "application/x-git-upload-pack-request"
        ):
            raise MethodNotAllowed("POST")
        return self.forward(request, **kwargs)

    def forward(self, request, slug, project_id, role, repository_id):
        if "repositories:read" not in request.auth.scopes.split():
            raise RepositoryError("repository_scope_required", 403)
        project = self.project(request, slug, project_id)
        row, _ = resolve_repository(project, role)
        if row.pk != repository_id or not managed_instance(row.instance):
            raise RepositoryError("repository_not_managed_binding", 409)
        self.repository = row
        # Confirm the upstream numeric identity and path with the caller's company API credential.
        api_credential = managed_credential(request.user, row, None, select=False)
        metadata = RepositoryProvider(row.instance, unseal(api_credential)).metadata(row.external_id)
        if metadata["path"] != row.path:
            raise RepositoryError("repository_identity_changed", 409)
        self.credential = managed_credential(request.user, row, None, git_read=True)
        return upload_pack(request, row, unseal(self.credential))


def upload_pack(request, row, token):
    advertisement = request.method == "GET"
    kind = "advertisement" if advertisement else "result"
    content_type = "application/x-git-upload-pack-" + kind
    auth = base64.b64encode(("oauth2:" + token).encode()).decode()
    url, pool = RepositoryTransport(row.instance).pinned_pool()
    path = url.path.removesuffix("/api/v4") + "/" + quote(row.path, safe="/") + ".git"
    headers = {"Host": url.netloc, "Authorization": "Basic " + auth, "Accept": content_type}
    if request.headers.get("Git-Protocol") == "version=2":
        headers["Git-Protocol"] = "version=2"
    if advertisement:
        path += "/info/refs?service=git-upload-pack"
    else:
        path += "/git-upload-pack"
        headers["Content-Type"] = "application/x-git-upload-pack-request"
        if request.headers.get("Content-Encoding") == "gzip":
            headers["Content-Encoding"] = "gzip"
    upstream = None
    try:
        upstream = pool.urlopen(
            request.method,
            path,
            headers=headers,
            body=None if advertisement else request.body,
            redirect=False,
            preload_content=False,
            retries=False,
        )
        if upstream.status != 200 or upstream.headers.get("Content-Type", "").split(";")[0] != content_type:
            raise RepositoryError(
                "upstream_git_read_denied" if upstream.status in (401, 403, 404) else "upstream_git_unavailable",
                403 if upstream.status in (401, 403, 404) else 502,
            )

        def chunks():
            yield from upstream.stream(64 * 1024, decode_content=False)

        response = StreamingHttpResponse(chunks(), content_type=content_type)
        # Django closes registered resources even when the caller disconnects before iteration.
        response._resource_closers.extend([upstream.close, pool.close])
        return response
    except BaseException as error:
        if upstream is not None:
            upstream.close()
        pool.close()
        if isinstance(error, (urllib3.exceptions.HTTPError, OSError)):
            raise RepositoryError("upstream_git_unavailable", 503) from None
        raise
