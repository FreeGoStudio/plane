# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

"""Session-authorized prototype builds and every immutable static resource."""

from urllib.parse import quote
import uuid
from django.conf import settings
from django.db import transaction
from django.http import Http404, HttpResponse, HttpResponseRedirect
from django.middleware.csrf import get_token
from django.shortcuts import get_object_or_404
from django.utils.html import format_html, format_html_join
from rest_framework.authentication import SessionAuthentication
from plane.api.middleware.api_authentication import APIKeyAuthentication
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from plane.db.models import ProjectMember, PrototypeBranch, PrototypeBuild
from .api import visible_projects
from .wbs import require_member
from .repository_bindings import resolve_repository
from .repository_provider import RepositoryProvider, sha
from .repository_transport import RepositoryError
from .vault import VaultError, selected_credential
from .prototype_branches import branch_key, branch_ref
from .prototype_artifacts import read_manifest, read_asset
from . import prototype_queue


def link(project_id=None, suffix=""):
    base = settings.PROTOTYPE_URL_PREFIX.rstrip("/") + "/"
    return base if project_id is None else f"{base}projects/{project_id}/{suffix}"


def build_data(row):
    return {
        "id": str(row.pk),
        "project_id": str(row.branch.project_id),
        "ref": row.branch.ref,
        "branch_key": row.branch.branch_key,
        "target": row.branch.target,
        "source_sha": row.source_sha,
        "mode": row.mode,
        "status": row.status,
        "reason": row.reason,
        "archive_digest": row.archive_digest,
        "published_at": row.published_at,
        "created_at": row.created_at,
        "retry_of": str(row.retry_of_id) if row.retry_of_id else None,
        "url": link(row.branch.project_id, f"builds/{row.pk}/") if row.status == "succeeded" else None,
    }


def page(title, body, status=200):
    return HttpResponse(
        format_html(
            '<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width">'
            "<title>{}</title><style>"
            "body{{font:15px/1.65 system-ui,sans-serif;color:#18253b;margin:0;padding:22px 3%;overflow-wrap:anywhere}}"
            "h1{{font-size:22px;border-bottom:1px solid #dbe3ef;padding-bottom:12px;margin:0 0 16px}}"
            "h2{{font-size:18px}}p{{color:#415371}}a{{color:#1656bf;text-underline-offset:4px}}"
            "iframe{{display:block;border:1px solid #dbe3ef;border-radius:6px;box-sizing:border-box}}"
            "input,textarea,button{{font:inherit;padding:6px 10px;border:1px solid #bcc9db;"
            "border-radius:5px;max-width:100%;box-sizing:border-box}}"
            "textarea{{display:block;width:100%;min-height:86px;margin-bottom:12px}}"
            "button{{background:#185ac1;color:white;border:0;cursor:pointer;margin:4px}}"
            "button[value=changes_requested]{{background:#9c381e}}li{{padding:6px}}"
            "</style><body><h1>{}</h1>{}</body></html>",
            title,
            title,
            body,
        ),
        status=status,
    )


class PrototypeAPI(APIView):
    authentication_classes = [SessionAuthentication, APIKeyAuthentication]
    permission_classes = [IsAuthenticated]

    def initial(self, request, *args, **kwargs):
        if not settings.PROTOTYPE_ENABLED:
            raise Http404
        super().initial(request, *args, **kwargs)
        if not request.user.is_active or request.user.is_bot:
            raise PermissionDenied("Active human account required")

    def project(self, request, project_id, write=False):
        project = get_object_or_404(visible_projects(request.user).select_related("workspace"), pk=project_id)
        require_member(request.user, project, write=write)
        return project

    def handle_exception(self, error):
        if isinstance(error, RepositoryError):
            return Response({"error": error.code}, status=error.status)
        if isinstance(error, VaultError):
            return Response({"error": str(error)}, status=403)
        return super().handle_exception(error)

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "private, no-store"
        response["Vary"] = "Cookie"
        response["X-Content-Type-Options"] = "nosniff"
        response["Referrer-Policy"] = "same-origin"
        response["X-Frame-Options"] = "SAMEORIGIN"
        return response


class PrototypePortal(PrototypeAPI):
    def get(self, request):
        projects = (
            visible_projects(request.user)
            .filter(
                pk__in=ProjectMember.objects.filter(member=request.user, is_active=True, role__gte=5).values(
                    "project_id"
                ),
                projectrepositorybinding__prototype_repository__isnull=False,
            )
            .order_by("name", "id")
        )
        return page(
            "项目原型",
            format_html(
                "<ul>{}</ul>",
                format_html_join(
                    "",
                    '<li><a href="{}">{}</a></li>',
                    ((link(p.pk), f"{p.workspace.slug} / {p.name}") for p in projects.select_related("workspace")),
                ),
            ),
        )


class PrototypeProject(PrototypeAPI):
    def get(self, request, project_id):
        project = self.project(request, project_id)
        repository, _ = resolve_repository(project, "prototype")
        key = branch_key("refs/heads/" + (repository.default_branch or "main"))
        if request.path.startswith("/api/prototype/"):
            from plane.db.models import RequirementReviewConfig

            branches = (
                PrototypeBranch.objects.filter(project=project, repository=repository, deleted=False)
                .select_related("latest_build", "published_build")
                .order_by("ref", "target")
            )
            items = (
                RequirementReviewConfig.objects.filter(
                    issue__project=project, enabled=True, issue__deleted_at__isnull=True
                )
                .exclude(adopted_sha="")
                .select_related("issue")
                .order_by("-updated_at")
            )
            return page(
                project.name + " · 原型",
                format_html(
                    '<p><a href="{}">默认分支</a> · <a href="{}">构建记录</a></p>'
                    "<h2>分支预览</h2><ul>{}</ul><h2>已采用需求</h2><ul>{}</ul>",
                    link(project.pk, f"branches/{key}/"),
                    link(project.pk, "status/"),
                    format_html_join(
                        "",
                        '<li><a href="{}">{} · {}</a>　{}　当前发布 {}</li>',
                        (
                            (
                                link(project.pk, f"branches/{b.branch_key}/?target={quote(b.target, safe='')}"),
                                b.ref.removeprefix("refs/heads/"),
                                b.target,
                                b.latest_build.status if b.latest_build else "等待构建",
                                b.published_build.source_sha[:12] if b.published_build else "暂无",
                            )
                            for b in branches
                        ),
                    ),
                    format_html_join(
                        "",
                        '<li><a href="{}">{}　{}</a></li>',
                        ((link(project.pk, f"issues/{x.pk}/"), x.adopted_branch, x.issue.name) for x in items),
                    ),
                ),
            )
        return HttpResponseRedirect(link(project.pk, f"branches/{key}/"))


class PrototypeBuilds(PrototypeAPI):
    def get(self, request, project_id):
        project = self.project(request, project_id)
        try:
            offset = int(request.query_params.get("offset", "0"))
            if not 0 <= offset <= 100000:
                raise ValueError()
        except ValueError:
            raise ValidationError("Invalid offset") from None
        rows = list(
            PrototypeBuild.objects.filter(branch__project=project)
            .select_related("branch")
            .order_by("-created_at", "-id")[offset : offset + 21]
        )
        return Response(
            {
                "project_id": str(project.pk),
                "csrf_token": get_token(request),
                "results": [build_data(x) for x in rows[:20]],
                "next_offset": offset + 20 if len(rows) > 20 else None,
            }
        )

    @transaction.atomic
    def post(self, request, project_id):
        project = self.project(request, project_id, write=True)
        data = request.data
        if not isinstance(data, dict) or set(data) - {"ref", "target", "mode", "source_sha", "retry_of"}:
            raise ValidationError("Invalid build input")
        ref, target = data.get("ref"), data.get("target")
        branch_key(ref)
        if not isinstance(target, str) or not target.strip():
            raise ValidationError("Build target required")
        if data.get("retry_of"):
            try:
                uuid.UUID(str(data["retry_of"]))
            except (ValueError, TypeError, AttributeError):
                raise ValidationError("Invalid retry build") from None
        if data.get("mode") == "fixed":
            try:
                sha(data.get("source_sha"))
            except RepositoryError:
                raise ValidationError("An exact commit SHA is required") from None
        repository, _ = resolve_repository(project, "prototype")
        _, token = selected_credential(request.user, repository)
        provider = RepositoryProvider(repository.instance, token)
        mode = data.get("mode", "publish")
        if mode == "fixed":
            if data.get("retry_of"):
                raise ValidationError("Fixed builds do not retry a branch")
            version = sha(data.get("source_sha")).lower()
            if provider.resolve(repository, version)[2].lower() != version:
                raise RepositoryError("upstream_version_mismatch", 502)
            row = prototype_queue.enqueue_fixed(project, target, ref, version)
        elif mode == "publish":
            if "source_sha" in data:
                raise ValidationError("A branch build fixes its SHA from the current remote state")
            row = prototype_queue.enqueue_current(
                project,
                target,
                ref,
                provider,
                trigger="retry" if data.get("retry_of") else "manual",
                retry_of=data.get("retry_of"),
            )
            if row is None:
                raise RepositoryError("prototype_branch_deleted", 410)
        else:
            raise ValidationError("Unknown build mode")
        # Snapshot the requester before this transaction becomes claimable.
        if "requested_by" not in row.snapshot:
            row.snapshot = {**row.snapshot, "requested_by": str(request.user.pk)}
            row.save(update_fields=["snapshot"])
        return Response(build_data(row), status=202)


class PrototypeBranchPreview(PrototypeAPI):
    def get(self, request, project_id, key):
        project = self.project(request, project_id)
        ref = branch_ref(key)
        repository, _ = resolve_repository(project, "prototype")
        rows = PrototypeBranch.objects.filter(project=project, repository=repository, ref=ref)
        target = request.query_params.get("target")
        if target:
            rows = rows.filter(target=target)
        candidates = list(rows.select_related("published_build", "latest_build")[:2])
        if len(candidates) > 1:
            raise RepositoryError("prototype_target_required", 409)
        if not candidates:
            return page(
                "暂无可用预览",
                format_html('<p>该分支尚无已发布构建。</p><a href="{}">查看构建记录</a>', link(project.pk, "status/")),
                status=404,
            )
        branch = candidates[0]
        if branch.deleted:
            return page("分支已删除", format_html("<p>{}</p>", ref), status=410)
        if not branch.published_build_id:
            return page(
                "暂无可用预览",
                format_html("<p>构建状态：{}</p>", branch.latest_build.status if branch.latest_build else "not_built"),
                status=409,
            )
        # Every document/resource thereafter uses this one immutable build URL.
        return HttpResponseRedirect(link(project.pk, f"builds/{branch.published_build_id}/"))


class PrototypeBuildPreview(PrototypeAPI):
    def get(self, request, project_id, build_id, asset=None):
        project = self.project(request, project_id)
        row = get_object_or_404(
            PrototypeBuild.objects.select_related("branch"), pk=build_id, branch__project=project, status="succeeded"
        )
        if request.headers.get("Service-Worker", "").lower() == "script":
            raise Http404  # A project worker must not take over other project paths.
        if asset is not None:
            raw, mime = read_asset(row, asset)
            return HttpResponse(raw, content_type=mime)
        manifest = read_manifest(row)
        entry = link(project.pk, f"builds/{row.pk}/assets/" + quote(manifest["entry"], safe="/"))
        app = link(project.pk, f"builds/{row.pk}/assets/" + quote(manifest.get("app", manifest["entry"]), safe="/"))
        latest = row.branch.latest_build
        return page(
            project.name + " · 原型",
            format_html(
                "<p>分支：{} · 来源：{} · 构建：{}</p><p>摘要：{}</p>"
                "<p>分支最近构建：{}；当前页面始终为上方固定版本。</p>"
                '<p><a href="{}">打开 Storybook</a> · <a href="{}">交互原型</a> · <a href="{}">构建记录</a></p>'
                '<iframe title="原型预览" src="{}" style="width:100%;height:80vh;border:0"></iframe>',
                row.branch.ref,
                row.source_sha,
                row.pk,
                row.archive_digest,
                latest.status if latest else "not_built",
                entry,
                app,
                link(project.pk, "status/"),
                app,
            ),
        )
