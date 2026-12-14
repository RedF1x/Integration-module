"""Access revocation and durable requests for the project sync worker.

All audience writers must lock ProjectSyncConfig before reading bindings or
changing issue recipients. The worker must commit revocation before its separate
card/recipient transaction; see docs/project-audience.md for the handoff contract.
"""

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F
from django.db.models.signals import pre_delete
from django.dispatch import receiver
from django.utils import timezone

from .models import (
    AudienceOptionBinding,
    AudienceReprocessRequest,
    JiraIssue,
    JiraIssueRecipient,
    ProjectSyncConfig,
)


def revoke_audience(connection, issue_ids, *, reason):
    """Revoke under the connection lock, retaining raw options for retry.

    Call in a transaction which commits BEFORE attempting the replacement card.
    access_version protects retries against acknowledging a newer invalidation.
    """
    with transaction.atomic():
        ProjectSyncConfig.objects.select_for_update().get(pk=connection.pk)
        issues = JiraIssue.objects.filter(
            project_id=connection.project_id,
            pk__in=issue_ids,
        )
        ids = list(issues.values_list("pk", flat=True))
        issues.update(
            publication_allowed=False,
            visibility_mode=JiraIssue.Visibility.CLOSED,
            audience_error=reason,
            access_version=F("access_version") + 1,
        )
        JiraIssueRecipient.objects.filter(issue_id__in=ids).delete()
        now = timezone.now()
        for issue in issues.only("pk", "access_version"):
            AudienceReprocessRequest.objects.update_or_create(
                issue=issue,
                defaults={
                    "connection": connection,
                    "access_version": issue.access_version,
                    "reason": reason,
                    "requested_at": now,
                    "next_attempt_at": now,
                    "attempts": 0,
                    "last_error": "",
                },
            )


def _invalidate_option(connection, option_id):
    ProjectSyncConfig.objects.filter(pk=connection.pk).update(
        audience_revision=F("audience_revision") + 1,
    )
    # Portable to SQLite tests and PostgreSQL; configuration edits are rare.
    # Include closed/unknown tasks so a newly added binding queues them too.
    affected = [
        issue.pk
        for issue in JiraIssue.objects.filter(project_id=connection.project_id)
        .only("pk", "audience_option_ids")
        .iterator()
        if option_id in issue.audience_option_ids
    ]
    revoke_audience(connection, affected, reason="audience_binding_changed")


def save_binding(binding, save):
    with transaction.atomic():
        connection = ProjectSyncConfig.objects.select_for_update().get(
            pk=binding.connection_id,
        )
        binding.connection = connection
        old = AudienceOptionBinding.objects.filter(pk=binding.pk).first()
        if old and (old.connection_id, old.option_id) != (
            binding.connection_id,
            binding.option_id,
        ):
            raise ValidationError("Для другого варианта создайте новую привязку.")
        binding.full_clean()
        result = save()
        if old is None or old.module_user_id != binding.module_user_id:
            _invalidate_option(connection, binding.option_id)
        return result


def save_connection(connection, save):
    with transaction.atomic():
        old = (
            ProjectSyncConfig.objects.select_for_update()
            .filter(
                pk=connection.pk,
            )
            .first()
        )
        if old and old.project_id != connection.project_id:
            raise ValidationError("Нельзя переносить подключение в другой проект.")
        if old:
            connection.audience_revision = old.audience_revision
        connection.full_clean()
        result = save()
        fields = ("board_id", "audience_field_id", "team_option_id")
        if old and any(
            getattr(old, name) != getattr(connection, name) for name in fields
        ):
            ProjectSyncConfig.objects.filter(pk=connection.pk).update(
                audience_revision=F("audience_revision") + 1,
            )
            connection.refresh_from_db(fields=["audience_revision"])
            revoke_audience(
                connection,
                JiraIssue.objects.filter(project=connection.project).values("pk"),
                reason="audience_config_changed",
            )
        return result


@receiver(pre_delete, sender=AudienceOptionBinding)
def binding_deleted(sender, instance, using, **kwargs):
    # Connection removal closes all its tasks below. Do not enqueue rows after
    # Django's Collector has already collected that connection's cascade.
    origin = kwargs.get("origin")
    if (
        isinstance(origin, ProjectSyncConfig)
        or getattr(origin, "model", None) is ProjectSyncConfig
    ):
        return
    # Collector wraps model, queryset and cascaded deletes in a transaction.
    connection = (
        ProjectSyncConfig.objects.using(using)
        .select_for_update()
        .filter(
            pk=instance.connection_id,
        )
        .first()
    )
    if connection:
        _invalidate_option(connection, instance.option_id)


@receiver(pre_delete, sender=ProjectSyncConfig)
def connection_deleted(sender, instance, using, **kwargs):
    ProjectSyncConfig.objects.using(using).select_for_update().get(pk=instance.pk)
    issues = JiraIssue.objects.using(using).filter(project_id=instance.project_id)
    JiraIssueRecipient.objects.using(using).filter(issue__in=issues).delete()
    issues.update(
        publication_allowed=False,
        visibility_mode=JiraIssue.Visibility.CLOSED,
        audience_error="connection_deleted",
        access_version=F("access_version") + 1,
    )
