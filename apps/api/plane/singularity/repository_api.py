# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

"""Session-authorized repository configuration and reads, never shared credentials."""

from collections.abc import Mapping
from django.conf import settings
from django.db import IntegrityError, transaction, models
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.middleware.csrf import get_token
from rest_framework import serializers
from rest_framework.authentication import SessionAuthentication
from rest_framework.exceptions import PermissionDenied, MethodNotAllowed
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from plane.db.models import (
    RepositoryInstance,
    ProjectRepository,
    RepositoryCredential,
    RepositorySelection,
    RepositoryAccessAudit,
    ManagedRepositoryConnection,
    ManagedGitReadConnection,
    RepositoryConnectionOptOut,
    ProjectMember,
    Project,
    ProjectRepositoryBinding,
    ProjectRepositoryBindingRevision,
)
from plane.license.models import InstanceAdmin
from .api import visible_projects, PersonalThrottle, WriteThrottle, DelegatedAuthentication
from .repository_provider import RepositoryProvider
from .repository_transport import RepositoryError, validate_instance
from .vault import VaultError, seal, unseal, require_owner, selected_credential
from .repository_management import serialized_project_operation


class StrictSerializer(serializers.Serializer):
    def to_internal_value(self, data):
        if not isinstance(data, Mapping) or set(data) - set(self.fields):
            raise serializers.ValidationError({"non_field_errors": ["Unknown fields"]})
        return super().to_internal_value(data)


class InstanceInput(StrictSerializer):
    name = serializers.CharField(max_length=160)
    provider = serializers.ChoiceField(choices=["gitlab"])
    api_url = serializers.URLField()
    web_url = serializers.URLField()
    allowed_networks = serializers.ListField(child=serializers.CharField(), default=list)
    allow_http = serializers.BooleanField(default=False)
    company_primary = serializers.BooleanField(default=False)


class CredentialInput(StrictSerializer):
    instance_id = serializers.UUIDField(required=False)
    label = serializers.CharField(max_length=160)
    token = serializers.CharField(max_length=8192, trim_whitespace=False, write_only=True)
    expires_at = serializers.DateTimeField(required=False, allow_null=True)


class AccessInput(StrictSerializer):
    credential_id = serializers.UUIDField(required=False, allow_null=True)
    anonymous = serializers.BooleanField(default=False)

    def validate(self, data):
        if data["anonymous"] == bool(data.get("credential_id")):
            raise serializers.ValidationError("Choose your credential or explicit anonymous access")
        return data


class RepositoryInput(AccessInput):
    instance_id = serializers.UUIDField()
    path = serializers.CharField(max_length=512)
    purpose = serializers.ChoiceField(choices=["development", "reference", "documentation", "prototype"])
    default_branch = serializers.CharField(max_length=255, required=False, allow_blank=True)


class RepositoryUpdate(StrictSerializer):
    purpose = serializers.ChoiceField(
        choices=["development", "reference", "documentation", "prototype"], required=False
    )
    default_branch = serializers.CharField(max_length=255, required=False, allow_blank=True)
    enabled = serializers.BooleanField(required=False)
    path = serializers.CharField(max_length=512, required=False)


def validated(serializer, data):
    instance = serializer(data=data)
    instance.is_valid(raise_exception=True)
    return instance.validated_data


def credential_data(row):
    return {
        "id": str(row.pk),
        "kind": row.kind,
        "instance_id": str(row.instance_id),
        "label": row.label,
        "expires_at": row.expires_at,
        "revoked_at": row.revoked_at,
        "validation_status": row.validation_status,
        "validated_at": row.validated_at,
        "external_actor_id": row.external_actor_id,
        "external_actor_label": row.external_actor_label,
    }


def chosen(user, instance, data):
    if data["anonymous"]:
        return None, None
    credential = get_object_or_404(
        RepositoryCredential.objects.select_related("instance"),
        pk=data.get("credential_id"),
        owner=user,
        instance=instance,
    )
    if credential.kind == "managed_git":
        raise VaultError("credential_unavailable")
    if credential.kind == "oauth":
        from .repository_connection import usable_connection

        credential = usable_connection(user, credential)
    require_owner(credential, user)
    return credential, unseal(credential)


class RepositoryAPI(APIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAuthenticated]
    throttle_classes = [PersonalThrottle, WriteThrottle]
    repository = None
    credential = None
    allow_bot_read = False

    def initial(self, request, *args, **kwargs):
        if not settings.SINGULARITY_REPOSITORIES_ENABLED:
            raise Http404
        super().initial(request, *args, **kwargs)
        if not request.user.is_active or (request.user.is_bot and not self.allow_bot_read):
            raise PermissionDenied("Active human account required")

    def handle_exception(self, error):
        if isinstance(error, RepositoryError):
            return Response({"error": error.code}, status=error.status)
        if isinstance(error, VaultError):
            return Response({"error": str(error)}, status=403)
        if isinstance(error, IntegrityError):
            return Response({"error": "configuration_conflict"}, status=409)
        return super().handle_exception(error)

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        actor = request.user if getattr(request.user, "is_authenticated", False) else None
        audit = RepositoryAccessAudit.objects.create(
            owner=actor,
            repository=self.repository,
            credential=self.credential,
            external_actor_id=self.credential.external_actor_id if self.credential else "",
            operation=f"{request.method}:{self.__class__.__name__}",
            result=str(response.status_code),
        )
        response["X-Trace-ID"] = str(audit.trace_id)
        response["Cache-Control"] = "no-store"
        return response

    def project(self, request, slug, project_id, admin=False):
        project = get_object_or_404(
            visible_projects(request.user).filter(
                pk__in=ProjectMember.objects.filter(member=request.user, is_active=True).values("project_id")
            ),
            pk=project_id,
            workspace__slug=slug,
        )
        if (
            admin
            and not ProjectMember.objects.filter(project=project, member=request.user, role=20, is_active=True).exists()
        ):
            raise PermissionDenied("Project administrator required")
        return project


class RepositoryInstances(RepositoryAPI):
    def get(self, request):
        return Response(
            list(
                RepositoryInstance.objects.filter(enabled=True, provider="gitlab").values(
                    "id", "name", "provider", "web_url", "company_primary"
                )
            )
        )

    def post(self, request):
        if not InstanceAdmin.objects.filter(user=request.user, role__gte=15).exists():
            raise PermissionDenied("Platform administrator required")
        data = validated(InstanceInput, request.data)
        data["api_url"] = data["api_url"].rstrip("/")
        data["web_url"] = data["web_url"].rstrip("/")
        instance = RepositoryInstance(**data)
        validate_instance(instance)
        instance.save()
        return Response({"id": str(instance.pk)}, status=201)


class RepositoryCredentials(RepositoryAPI):
    def get(self, request, pk=None):
        rows = RepositoryCredential.objects.filter(owner=request.user, instance__provider="gitlab").order_by(
            "-created_at"
        )
        return Response(
            credential_data(get_object_or_404(rows, pk=pk)) if pk else [credential_data(row) for row in rows]
        )

    @transaction.atomic
    def post(self, request, pk=None):
        data = validated(CredentialInput, request.data)
        if pk:
            row = get_object_or_404(
                RepositoryCredential.objects.select_for_update(), pk=pk, owner=request.user, instance__provider="gitlab"
            )
            if row.kind in ("managed_pat", "managed_git"):
                raise serializers.ValidationError("Managed credentials cannot be edited")
            if row.revoked_at or (data.get("instance_id") and data["instance_id"] != row.instance_id):
                raise serializers.ValidationError("Revoked credentials and credential instances cannot be changed")
        else:
            instance = get_object_or_404(
                RepositoryInstance, pk=data.get("instance_id"), enabled=True, provider="gitlab"
            )
            row = RepositoryCredential(owner=request.user, instance=instance)
        row.label, row.expires_at = data["label"], data.get("expires_at")
        if row.expires_at and row.expires_at <= timezone.now():
            raise serializers.ValidationError("Expiry must be in the future")
        seal(row, data["token"])
        # /user only proves actor identity; repository permissions are checked per read.
        row.external_actor_id, row.external_actor_label = RepositoryProvider(row.instance, data["token"]).actor()
        row.validated_at, row.validation_status = timezone.now(), "identity_verified"
        row.save()
        self.credential = row
        return Response(credential_data(row), status=200 if pk else 201)

    def delete(self, request, pk=None):
        if pk is None:
            raise MethodNotAllowed("DELETE")
        row = get_object_or_404(RepositoryCredential, owner=request.user, pk=pk)
        connections = (
            ManagedGitReadConnection.objects if row.kind == "managed_git" else ManagedRepositoryConnection.objects
        )
        connections.filter(owner=request.user, credential=row).update(status="revoked", next_attempt_at=timezone.now())
        row.revoked_at, row.encrypted_material, row.validation_status = timezone.now(), "", "revoked"
        row.save(update_fields=["revoked_at", "encrypted_material", "validation_status", "updated_at"])
        self.credential = row
        return Response(status=204)


class ProjectRepositories(RepositoryAPI):
    def get(self, request, slug, project_id, pk=None):
        project = self.project(request, slug, project_id)
        rows = ProjectRepository.objects.filter(project=project, instance__provider="gitlab").select_related("instance")
        selections = {
            row.repository_id: row
            for row in RepositorySelection.objects.filter(owner=request.user, repository__project=project)
        }
        result = []
        for row in rows:
            selection = selections.get(row.pk)
            result.append(
                {
                    "id": str(row.pk),
                    "instance_id": str(row.instance_id),
                    "instance_name": row.instance.name,
                    "path": row.path,
                    "external_id": row.external_id,
                    "purpose": row.purpose,
                    "default_branch": row.default_branch,
                    "enabled": row.enabled,
                    "credential_id": str(selection.credential_id) if selection and selection.credential_id else None,
                    "anonymous": bool(selection and selection.anonymous),
                    "provider": row.instance.provider,
                }
            )
        return Response(result)

    @transaction.atomic
    def post(self, request, slug, project_id, pk=None):
        if pk is not None:
            raise MethodNotAllowed("POST")
        project = self.project(request, slug, project_id, admin=True)
        data = validated(RepositoryInput, request.data)
        instance = get_object_or_404(RepositoryInstance, pk=data["instance_id"], enabled=True, provider="gitlab")
        self.credential, token = chosen(request.user, instance, data)
        metadata = RepositoryProvider(instance, token).metadata(data["path"], by_id=False)
        row = ProjectRepository.objects.create(project=project, instance=instance, **metadata, purpose=data["purpose"])
        if "default_branch" in data:
            row.default_branch = data["default_branch"]
            row.save(update_fields=["default_branch"])
        RepositorySelection.objects.create(
            owner=request.user, repository=row, credential=self.credential, anonymous=data["anonymous"]
        )
        self.repository = row
        return Response({"id": str(row.pk), **metadata}, status=201)

    @serialized_project_operation
    @transaction.atomic
    def patch(self, request, slug, project_id, pk=None):
        if pk is None:
            raise MethodNotAllowed("PATCH")
        project = self.project(request, slug, project_id, admin=True)
        Project.objects.select_for_update().get(pk=project.pk)
        row = get_object_or_404(ProjectRepository, project=project, pk=pk)
        data = validated(RepositoryUpdate, request.data)
        if data.get("path", row.path) != row.path:
            self.credential, token = selected_credential(request.user, row)
            metadata = RepositoryProvider(row.instance, token).metadata(data["path"], by_id=False)
            if metadata["external_id"] != row.external_id:
                raise RepositoryError("repository_identity_changed_use_rebinding", 409)
            data["path"] = metadata["path"]
            from .repository_bindings import binding_data

            binding = ProjectRepositoryBinding.objects.filter(project=project).first()
            if binding and row.pk in (binding.documentation_repository_id, binding.prototype_repository_id):
                # The old revision stays immutable; append the verified new address after saving below.
                row.path = data["path"]
                row.save(update_fields=["path"])
                binding.revision += 1
                binding.save(update_fields=["revision"])
                ProjectRepositoryBindingRevision.objects.create(
                    project=project, revision=binding.revision, snapshot=binding_data(binding), changed_by=request.user
                )
        if (
            data.get("purpose", row.purpose) != row.purpose
            and ProjectRepositoryBinding.objects.filter(
                models.Q(documentation_repository=row) | models.Q(prototype_repository=row)
            ).exists()
        ):
            raise RepositoryError("bound_repository_purpose_locked", 409)
        for field, value in data.items():
            setattr(row, field, value)
        row.save()
        self.repository = row
        return Response({"id": str(row.pk), "enabled": row.enabled})


class BindingInput(StrictSerializer):
    expected_revision = serializers.IntegerField(min_value=0)
    documentation_repository_id = serializers.UUIDField(required=False)
    prototype_repository_id = serializers.UUIDField(required=False)


class ProjectRepositoryBindings(RepositoryAPI):
    def get(self, request, slug, project_id):
        from .repository_bindings import binding_data

        project = self.project(request, slug, project_id)
        binding = ProjectRepositoryBinding.objects.filter(project=project).first()
        return Response(binding_data(binding))

    @serialized_project_operation
    @transaction.atomic
    def patch(self, request, slug, project_id):
        from .repository_bindings import binding_data, ROLES

        project = self.project(request, slug, project_id, admin=True)
        data = validated(BindingInput, request.data)
        # Serialize first configuration as well as concurrent replacements.
        Project.objects.select_for_update().get(pk=project.pk)
        binding, _ = ProjectRepositoryBinding.objects.get_or_create(project=project)
        if binding.revision != data["expected_revision"]:
            raise RepositoryError("repository_binding_revision_conflict", 409)
        changed = False
        for role in ROLES:
            field = role + "_repository_id"
            if field not in data:
                continue
            row = get_object_or_404(ProjectRepository, pk=data[field], project=project)
            if row.purpose != role or not row.enabled or not row.instance.enabled:
                raise RepositoryError("invalid_repository_binding", 400)
            changed |= getattr(binding, field) != row.pk
            setattr(binding, role + "_repository", row)
        if changed:
            binding.revision += 1
            binding.save()
            ProjectRepositoryBindingRevision.objects.create(
                project=project, revision=binding.revision, snapshot=binding_data(binding), changed_by=request.user
            )
        return Response(binding_data(binding))


class RepositoryAccess(RepositoryAPI):
    def row(self, request, slug, project_id, pk):
        project = self.project(request, slug, project_id)
        self.repository = get_object_or_404(
            ProjectRepository.objects.select_related("instance"),
            project=project,
            pk=pk,
            enabled=True,
            instance__enabled=True,
            instance__provider="gitlab",
        )
        return self.repository

    def handle_exception(self, error):
        from .repository_oauth import project_url

        if self.repository and (
            isinstance(error, VaultError)
            and str(error) in ("select_repository_credential", "credential_unavailable")
            or isinstance(error, RepositoryError)
            and error.code == "upstream_authentication_required"
        ):
            return Response(
                {
                    "error": "repository_authorization_required",
                    "status": "authorization_required",
                    "authorization_url": project_url(self.repository),
                    "message": "Open this project repository in Plane, connect your account, then retry the same read.",
                },
                status=403,
            )
        return super().handle_exception(error)

    def post(self, request, slug, project_id, pk, operation=None):
        if operation is not None:
            raise MethodNotAllowed("POST")
        row = self.row(request, slug, project_id, pk)
        data = validated(AccessInput, request.data)
        self.credential, token = chosen(request.user, row.instance, data)
        RepositoryProvider(row.instance, token).metadata(row.external_id)
        RepositorySelection.objects.update_or_create(
            owner=request.user, repository=row, defaults={"credential": self.credential, "anonymous": data["anonymous"]}
        )
        RepositoryConnectionOptOut.objects.filter(owner=request.user, repository=row).delete()
        return Response({"configured": True})

    def get(self, request, slug, project_id, pk, operation=None):
        if operation not in ("tree", "file"):
            raise MethodNotAllowed("GET")
        row = self.row(request, slug, project_id, pk)
        self.credential, token = selected_credential(request.user, row)
        ref, path = request.query_params.get("ref", ""), request.query_params.get("path", "")
        if operation == "tree":
            try:
                page = int(request.query_params.get("page", "1"))
            except ValueError:
                raise serializers.ValidationError("Invalid page") from None

        def read(material):
            provider = RepositoryProvider(row.instance, material)
            return provider.directory(row, ref, path, page) if operation == "tree" else provider.file(row, ref, path)

        try:
            return Response(read(token))
        except RepositoryError as error:
            if (
                error.code != "upstream_authentication_required"
                or not self.credential
                or self.credential.kind != "managed_pat"
            ):
                raise
            from .repository_managed import recover_managed_read

            self.credential = recover_managed_read(request.user, self.credential)
            return Response(read(unseal(self.credential)))


class ProjectRepositoryConnections(RepositoryAccess):
    """Personal connection operations remain session-only and project-scoped."""

    def get(self, request, slug, project_id, pk=None):
        project = self.project(request, slug, project_id)
        hosts = RepositoryInstance.objects.filter(enabled=True, provider="gitlab")
        can_manage = ProjectMember.objects.filter(
            project=project, member=request.user, role=20, is_active=True
        ).exists()
        if not can_manage:
            hosts = hosts.filter(pk__in=ProjectRepository.objects.filter(project=project).values("instance_id"))
        credentials = RepositoryCredential.objects.filter(
            owner=request.user, revoked_at__isnull=True, instance__in=hosts
        ).exclude(kind="managed_git")
        from .repository_oauth import oauth_config

        def host_data(host):
            try:
                oauth_config(host)
                available = True
            except RepositoryError:
                available = False
            return {
                "id": str(host.pk),
                "name": host.name,
                "web_url": host.web_url,
                "provider": host.provider,
                "oauth_available": available,
            }

        return Response(
            {
                "csrf_token": get_token(request),
                "hosts": [host_data(host) for host in hosts],
                "credentials": [credential_data(row) for row in credentials],
                "can_manage": can_manage,
                "can_configure_oauth": InstanceAdmin.objects.filter(user=request.user, role__gte=15).exists(),
            }
        )

    def post(self, request, slug, project_id, pk):
        row = self.row(request, slug, project_id, pk)
        if request.data.get("method") == "connect" and set(request.data) == {"method"}:
            from .repository_add import available_credentials
            from .repository_connection import usable_connection
            from .repository_managed import managed_instance
            from .repository_oauth import start

            selection = RepositorySelection.objects.filter(owner=request.user, repository=row).first()
            choices = available_credentials(request.user, row.instance)
            if selection or managed_instance(row.instance):
                # Explicit reconnect clears only this owner's opt-out.
                RepositoryConnectionOptOut.objects.filter(owner=request.user, repository=row).delete()
                credential, token = selected_credential(request.user, row)
            elif choices:
                credential = usable_connection(request.user, choices[0])
                token = unseal(credential)
            else:
                return Response(start(request, row))
            RepositoryProvider(row.instance, token).metadata(row.external_id)
            RepositorySelection.objects.update_or_create(
                owner=request.user, repository=row, defaults={"credential": credential, "anonymous": credential is None}
            )
            self.credential = credential
            return Response({"connected": True})
        if request.data.get("method") == "oauth" and set(request.data) == {"method"}:
            from .repository_oauth import start

            return Response(start(request, row))
        data = validated(CredentialInput, request.data)
        if data.get("instance_id") and data["instance_id"] != row.instance_id:
            raise serializers.ValidationError("Credential instance does not match repository")
        provider = RepositoryProvider(row.instance, data["token"])
        actor_id, actor_label = provider.actor()
        provider.metadata(row.external_id)
        if data.get("expires_at") and data["expires_at"] <= timezone.now():
            raise serializers.ValidationError("Expiry must be in the future")
        with transaction.atomic():
            credential = RepositoryCredential(
                owner=request.user,
                instance=row.instance,
                label=data["label"],
                expires_at=data.get("expires_at"),
                external_actor_id=actor_id,
                external_actor_label=actor_label,
                validated_at=timezone.now(),
                validation_status="identity_verified",
            )
            seal(credential, data["token"])
            credential.save()
            RepositorySelection.objects.update_or_create(
                owner=request.user, repository=row, defaults={"credential": credential, "anonymous": False}
            )
        self.credential = credential
        return Response(credential_data(credential), status=201)

    def delete(self, request, slug, project_id, pk):
        row = self.row(request, slug, project_id, pk)
        from .repository_managed import managed_instance

        if managed_instance(row.instance):
            RepositoryConnectionOptOut.objects.get_or_create(owner=request.user, repository=row)
        RepositorySelection.objects.filter(owner=request.user, repository=row).delete()
        return Response(status=204)


class DelegatedRepositoryRead(RepositoryAccess):
    authentication_classes = [DelegatedAuthentication]
    http_method_names = ["get", "head", "options"]

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if "repositories:read" not in request.auth.scopes.split():
            raise RepositoryError("repository_scope_required", 403)

    def get(self, request, slug, project_id, pk=None, operation=None):
        if pk is None:
            response = ProjectRepositories.get(self, request, slug, project_id)
            return Response({"results": response.data})
        return super().get(request, slug, project_id, pk, operation)

    def row(self, request, slug, project_id, pk):
        from .repository_bindings import resolve_repository, ROLES

        row = super().row(request, slug, project_id, pk)
        if row.purpose in ROLES:
            bound, _ = resolve_repository(row.project, row.purpose)
            if bound.pk != row.pk:
                raise RepositoryError("repository_not_project_binding", 409)
        return row


class BoundRepositoryRead(RepositoryAccess):
    def get(self, request, slug, project_id, role, operation=None):
        from .repository_bindings import resolve_repository, repository_identity

        project = self.project(request, slug, project_id)
        row, revision = resolve_repository(project, role)
        self.repository = row
        if operation is None:
            return Response({**repository_identity(row), "binding_revision": revision})
        return super().get(request, slug, project_id, row.pk, operation)


class DelegatedBoundRepositoryRead(BoundRepositoryRead, DelegatedRepositoryRead):
    authentication_classes = [DelegatedAuthentication]
    http_method_names = ["get", "head", "options"]
    # Execution PATs may resolve project identity; configuration stays human-only.
    allow_bot_read = True
