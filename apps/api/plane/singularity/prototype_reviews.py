# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

from django.db import transaction
from django.middleware.csrf import get_token
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.html import format_html, format_html_join
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from plane.db.models import Issue, PrototypeBuild, PrototypeReview, RequirementAdoption
from .prototype_api import PrototypeAPI, build_data, page, link, read_manifest
from .prototype_queue import enqueue_fixed
from .repository_bindings import resolve_repository
from .repository_provider import RepositoryProvider, sha
from .requirement_review import current_input
from .vault import selected_credential
from .wbs import WbsConflict


def basis(issue):
    adoption = (
        RequirementAdoption.objects.filter(config_id=issue.pk, status="completed")
        .select_related("run")
        .order_by("-completed_at")
        .first()
    )
    if not adoption or not adoption.merged_sha:
        raise WbsConflict("请先采用需求文档")
    config = current_input(adoption.run)
    if not config.enabled or config.adopted_sha != adoption.merged_sha:
        raise WbsConflict("需求文档已变化")
    return adoption


def verify_tip(user, project, ref, expected):
    repo, _ = resolve_repository(project, "prototype")
    _, token = selected_credential(user, repo)
    if RepositoryProvider(repo.instance, token).branch(repo, ref)["commit_sha"].lower() != expected:
        raise WbsConflict("原型分支已经变化，请核对最新提交")
    return repo


def details(review):
    build = review.build
    return dict(
        id=review.pk,
        status=review.status,
        issue=review.issue_id,
        build=build_data(build),
        digest=review.digest,
        prd_sha=review.adoption.merged_sha,
        submitted_at=review.submitted_at,
        reviewer=review.reviewer_id,
        feedback=review.feedback,
        decided_at=review.decided_at,
        url=link(build.branch.project_id, f"reviews/{review.pk}/"),
    )


class Candidates(PrototypeAPI):
    def get(self, request, project_id, issue_id):
        project = self.project(request, project_id)
        issue = get_object_or_404(Issue.issue_objects, project=project, pk=issue_id)
        rows = (
            PrototypeBuild.objects.filter(branch__project=project, snapshot__issue=str(issue.pk))
            .select_related("branch")
            .order_by("-created_at")[:50]
        )
        if request.query_params.get("json"):
            return Response([build_data(r) for r in rows])
        csrf = get_token(request)
        cards = []
        for row in rows:
            action = ""
            if row.published_at:
                review = PrototypeReview.objects.filter(build=row).first()
                action = (
                    format_html('<a href="{}">查看评审</a>', details(review)["url"])
                    if review
                    else format_html('<button name="submit" value="{}">提交人工评审</button>', row.pk)
                )
            elif row.status == "succeeded":
                action = format_html('<button name="publish" value="{}">发布固定预览</button>', row.pk)
            cards.append(
                (row.source_sha, row.branch.target, row.status, row.reason, build_data(row)["url"] or "", action)
            )
        return page(
            issue.name + " · 原型发布",
            format_html(
                '<form method="post"><input type="hidden" name="csrfmiddlewaretoken" value="{}">'
                '<label>原型目标 <input name="target"></label> <label>完整提交 SHA <input name="source_sha" size="44"></label> <button>构建需求分支</button>'
                "<p>构建期间请刷新查看进度。发布固定预览后可以提交人工评审。</p>{}</form>",
                csrf,
                format_html_join("", '<p><code>{}</code> · {} · {} {} <a href="{}">查看</a> {}</p>', cards),
            ),
        )

    @transaction.atomic
    def post(self, request, project_id, issue_id):
        project = self.project(request, project_id, write=True)
        issue = get_object_or_404(Issue.issue_objects.select_for_update(of=("self",)), project=project, pk=issue_id)
        data = request.data
        existing = data.get("publish") or data.get("submit")
        if existing:
            row = get_object_or_404(
                PrototypeBuild.objects.select_for_update(),
                pk=existing,
                branch__project=project,
                snapshot__issue=str(issue.pk),
                status="succeeded",
            )
            if data.get("submit") and (prior := PrototypeReview.objects.filter(build=row).first()):
                return result(request, details(prior))
        adoption = basis(issue)
        ref = "refs/heads/" + adoption.config.adopted_branch
        if not existing:
            version = sha(data.get("source_sha")).lower()
            repo = verify_tip(request.user, project, ref, version)
            target = data.get("target")
            row = (
                PrototypeBuild.objects.filter(
                    branch__repository=repo,
                    branch__ref=ref,
                    branch__target=target,
                    source_sha=version,
                    snapshot__issue=str(issue.pk),
                    snapshot__adoption=str(adoption.pk),
                    status__in=["queued", "running", "succeeded"],
                )
                .exclude(prototypereview__status="changes_requested")
                .first()
            )
            if not row:
                row = enqueue_fixed(project, target, ref, version)
                if row.branch.repository_id != repo.pk:
                    raise WbsConflict("仓库绑定已变化")
                row.snapshot.update(issue=str(issue.pk), adoption=str(adoption.pk), requested_by=str(request.user.pk))
                row.save(update_fields=["snapshot"])
            return result(request, build_data(row), 202)
        repo = verify_tip(request.user, project, ref, row.source_sha)
        if (
            row.branch.ref != ref
            or row.branch.repository_id != repo.pk
            or row.snapshot.get("adoption") != str(adoption.pk)
        ):
            raise WbsConflict("构建依据已变化")
        read_manifest(row)
        if data.get("publish"):
            if not row.published_at:
                row.published_at = timezone.now()
                row.reason = "preview_published"
                row.save(update_fields=["published_at", "reason"])
            return result(request, build_data(row))
        if not row.published_at:
            raise WbsConflict("请先发布固定预览")
        review = PrototypeReview.objects.create(
            build=row, issue=issue, adoption=adoption, submitter=request.user, digest=row.archive_digest
        )
        return result(request, details(review), 201)


def result(request, data, status=200):
    from django.http import HttpResponseRedirect

    if request.content_type == "application/x-www-form-urlencoded":
        return HttpResponseRedirect(data["url"] if "digest" in data else request.path)
    return Response(data, status=status)


class Review(PrototypeAPI):
    def get(self, request, project_id, review_id):
        project = self.project(request, project_id)
        r = get_object_or_404(PrototypeReview, pk=review_id, issue__project=project, build__branch__project=project)
        if request.query_params.get("json"):
            return Response(details(r))
        controls = ""
        if r.status == "pending" and request.auth is None:
            controls = format_html(
                '<form method="post"><input type="hidden" name="csrfmiddlewaretoken" value="{}"><textarea name="feedback" maxlength="5000" placeholder="填写评审意见，要求修改时必填"></textarea><label><input type="checkbox" name="confirmed" value="yes" required> 我已核对此固定版本，确认提交评审决定</label> <button name="decision" value="approved">通过</button> <button name="decision" value="changes_requested">要求修改</button></form>',
                get_token(request),
            )
        return page(
            project.name + " · 原型评审",
            format_html(
                '<h2>{}-{}　{}</h2><p>状态　{}　提交人　{}　{}</p><p>需求版本　{}<br>原型版本　{}<br>构建摘要　{}</p><p><a href="{}">打开固定预览</a> · <a href="{}">工作项原型记录</a></p><iframe title="固定版本" width="100%" height="880" src="{}"></iframe><p>{}</p>{}',
                project.identifier,
                r.issue.sequence_id,
                r.issue.name,
                {"pending": "待人工评审", "approved": "已通过", "changes_requested": "要求修改"}[r.status],
                r.submitter.display_name,
                r.submitted_at,
                r.adoption.merged_sha,
                r.build.source_sha,
                r.digest,
                details(r)["build"]["url"],
                link(project.pk, f"issues/{r.issue_id}/"),
                details(r)["build"]["url"],
                r.feedback,
                controls,
            ),
        )

    @transaction.atomic
    def post(self, request, project_id, review_id):
        project = self.project(request, project_id, write=True)
        r = get_object_or_404(
            PrototypeReview.objects.select_for_update(),
            pk=review_id,
            issue__project=project,
            build__branch__project=project,
        )
        if request.auth is not None or request.data.get("confirmed") != "yes":
            raise PermissionDenied("请登录 Plane 并确认已核对固定版本")
        if r.status != "pending":
            raise WbsConflict("此评审已结束")
        decision = request.data.get("decision")
        feedback = request.data.get("feedback", "")
        if (
            decision not in ("approved", "changes_requested")
            or not isinstance(feedback, str)
            or len(feedback) > 5000
            or (decision == "changes_requested" and not feedback.strip())
        ):
            raise ValidationError("请选择评审结果，要求修改时需填写意见")
        if decision == "approved":
            repo, _ = resolve_repository(project, "prototype")
            if (
                repo.pk != r.build.branch.repository_id
                or r.digest != r.build.archive_digest
                or basis(r.issue).pk != r.adoption_id
            ):
                raise WbsConflict("评审依据已变化")
            read_manifest(r.build)
        r.status = decision
        r.feedback = feedback.strip()
        r.reviewer = request.user
        r.decided_at = timezone.now()
        r.save()
        return result(request, details(r))
