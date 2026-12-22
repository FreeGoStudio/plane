# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

"""Durable prototype build intents, branch incarnations and immutable build evidence."""

import uuid
from django.db import models
from django.db.models import Q
from django.utils import timezone


class PrototypeQueueLock(models.Model):
    """One database mutex for all queue mutations, including the first worker claim."""

    id = models.PositiveSmallIntegerField(primary_key=True, default=1)

    class Meta:
        constraints = [models.CheckConstraint(condition=Q(id=1), name="prototype_queue_singleton")]


class PrototypeBranch(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey("db.Project", on_delete=models.PROTECT)
    repository = models.ForeignKey("db.ProjectRepository", on_delete=models.PROTECT)
    target = models.CharField(max_length=255)
    ref = models.CharField(max_length=1024)
    branch_key = models.TextField()
    lifecycle = models.UUIDField(default=uuid.uuid4, editable=False)
    source_event = models.PositiveBigIntegerField(default=0)
    source_generation = models.PositiveBigIntegerField(default=0)
    version = models.PositiveBigIntegerField(default=0)
    source_sha = models.CharField(max_length=64, blank=True)
    deleted = models.BooleanField(default=True)
    latest_build = models.ForeignKey("db.PrototypeBuild", null=True, on_delete=models.PROTECT, related_name="+")
    published_build = models.ForeignKey("db.PrototypeBuild", null=True, on_delete=models.PROTECT, related_name="+")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["project", "repository", "target", "ref"], name="prototype_branch_group_once"
            )
        ]


class PrototypeBuild(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    branch = models.ForeignKey(PrototypeBranch, on_delete=models.PROTECT)
    lifecycle = models.UUIDField()
    version = models.PositiveBigIntegerField()
    source_sha = models.CharField(max_length=64)
    mode = models.CharField(max_length=16, choices=[("publish", "Publish"), ("fixed", "Fixed")])
    trigger = models.CharField(max_length=16)
    snapshot = models.JSONField()
    retry_of = models.ForeignKey("self", null=True, on_delete=models.PROTECT)
    status = models.CharField(max_length=16, default="queued")
    reason = models.CharField(max_length=80, blank=True)
    execution_token = models.UUIDField(null=True, editable=False)
    execution_id = models.CharField(max_length=255, blank=True)
    archive_digest = models.CharField(max_length=64, blank=True)
    archive_path = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True)
    finished_at = models.DateTimeField(null=True)
    published_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["status"], condition=Q(status="running"), name="prototype_one_running"),
            models.UniqueConstraint(
                fields=["branch"], condition=Q(status="queued", mode="publish"), name="prototype_one_pending_publish"
            ),
            models.UniqueConstraint(
                fields=["branch", "lifecycle", "version"],
                condition=Q(status__in=["queued", "running"], mode="publish"),
                name="prototype_active_version_once",
            ),
            models.CheckConstraint(
                condition=Q(status__in=["queued", "running", "succeeded", "failed", "superseded", "cancelled"]),
                name="prototype_build_valid_status",
            ),
        ]
        indexes = [models.Index(fields=["status", "created_at"], name="prototype_queue_order")]


class PrototypeBranchEvent(models.Model):
    branch = models.ForeignKey(PrototypeBranch, on_delete=models.PROTECT)
    event_key = models.CharField(max_length=128)
    deletion = models.BooleanField(default=False)
    lifecycle = models.UUIDField()
    build = models.ForeignKey(PrototypeBuild, null=True, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["branch", "event_key"], name="prototype_branch_event_once")]


class PrototypeReview(models.Model):
    """Immutable candidate, with a single human decision."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    build = models.OneToOneField(PrototypeBuild, on_delete=models.PROTECT)
    issue = models.ForeignKey("db.Issue", on_delete=models.CASCADE)
    adoption = models.ForeignKey("db.RequirementAdoption", on_delete=models.PROTECT)
    submitter = models.ForeignKey("db.User", on_delete=models.PROTECT, related_name="+")
    reviewer = models.ForeignKey("db.User", null=True, on_delete=models.PROTECT, related_name="+")
    digest = models.CharField(max_length=64)
    status = models.CharField(max_length=20, default="pending")
    feedback = models.TextField(blank=True)
    submitted_at = models.DateTimeField(auto_now_add=True)
    decided_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(status__in=["pending", "approved", "changes_requested"]), name="prototype_review_state"
            ),
        ]


class PrototypeExecutor(models.Model):
    """One encrypted read-only project identity and inbound hook per repository."""

    repository = models.OneToOneField("db.ProjectRepository", primary_key=True, on_delete=models.CASCADE)
    status = models.CharField(max_length=24, default="pending")
    error_code = models.CharField(max_length=100, blank=True)
    token_id = models.PositiveBigIntegerField(null=True)
    actor_id = models.CharField(max_length=64, blank=True)
    expires_at = models.DateField(null=True)
    key_version = models.CharField(max_length=32, blank=True)
    encrypted_material = models.TextField(blank=True)
    issuance_name = models.CharField(max_length=100, blank=True)
    retired_tokens = models.JSONField(default=list)
    next_check_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)
    credential_namespace = "prototype-reader-v1"
    hook_id = models.PositiveBigIntegerField(null=True)
    hook_digest = models.CharField(max_length=64, blank=True)


class PrototypePush(models.Model):
    """Minimal durable delivery receipt. No source, actor, or token payloads."""

    repository = models.ForeignKey("db.ProjectRepository", on_delete=models.CASCADE)
    event_key = models.CharField(max_length=128)
    ref = models.CharField(max_length=1024)
    before = models.CharField(max_length=64)
    after = models.CharField(max_length=64)
    status = models.CharField(max_length=16, default="pending")
    attempts = models.PositiveIntegerField(default=0)
    next_attempt_at = models.DateTimeField(default=timezone.now)
    error_code = models.CharField(max_length=100, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["repository", "event_key"], name="prototype_push_once"),
        ]
        indexes = [models.Index(fields=["status", "next_attempt_at"], name="prototype_push_due")]
