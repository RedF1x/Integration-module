"""Запись одной карточки. Вызывается под sync_lock(connection.pk)."""

from dataclasses import dataclass
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import DataError, transaction
from django.db.models import F
from django.utils import timezone

from jira_integration import models
from jira_integration.audience import revoke_audience
from jira_integration.normalizer.issues import normalize
from jira_integration.policy.audience import AudienceDecision, AudiencePolicy

from .django_store import DjangoStore


class StaleAudience(RuntimeError):
    """Требуется заново прочитать настройки и задачу."""


@dataclass(frozen=True)
class PendingIssue:
    decision: AudienceDecision
    recipients: tuple
    pk: int | None
    version: int | None
    revision: int
    connection_id: int


class AudienceWriter:
    def __init__(self, connection, fields=()):
        self.connection_id = connection.pk
        self.revision = connection.audience_revision
        self.board_id = connection.board_id
        self.project_jira_id = connection.project.jira_id
        self.policy = AudiencePolicy(connection, fields)

    def _lock(self, identity):
        config = models.ProjectSyncConfig.objects.select_for_update().get(
            pk=self.connection_id
        )
        if (
            config.audience_revision != self.revision
            or config.project.project_key != self.policy.project_key
            or config.project.jira_id != self.project_jira_id
            or not config.project.is_enabled
            or config.board_id != self.board_id
            or config.audience_field_id != self.policy.field_id
            or config.team_option_id != self.policy.team_id
        ):
            raise StaleAudience
        issue = (
            models.JiraIssue.objects.select_for_update()
            .filter(project_id=config.project_id, jira_id=identity)
            .first()
        )
        return config, issue

    def _resolve(self, decision):
        if decision.mode != "selected":
            return decision, ()
        pairs = models.AudienceOptionBinding.objects.filter(
            connection_id=self.connection_id, option_id__in=decision.option_ids
        ).values_list("option_id", "module_user_id")
        return decision.resolve(dict(pairs))

    @transaction.atomic(durable=True)
    def prepare(self, row, *, expected_version=None):
        """Отзыв фиксируется раньше нормализации, независимо от результата записи."""
        decision = self.policy.evaluate(row)
        config, issue = self._lock(decision.jira_id)
        if expected_version is not None and (
            not issue or issue.access_version != expected_version
        ):
            raise StaleAudience
        decision, recipients = self._resolve(decision)
        if issue:
            old = set(
                models.JiraIssueRecipient.objects.filter(issue=issue).values_list(
                    "module_user_id", flat=True
                )
            )
            changed = (
                issue.visibility_mode != decision.mode
                or old != set(recipients)
                or issue.audience_field_id != decision.field_id
                or set(issue.audience_option_ids) != set(decision.option_ids)
                or issue.publication_allowed != decision.publication_allowed
            )
            awaiting_retry = (
                issue.visibility_mode == "closed"
                and not issue.publication_allowed
                and models.AudienceReprocessRequest.objects.filter(
                    connection=config, issue=issue, access_version=issue.access_version
                ).exists()
            )
            if changed and not awaiting_retry:
                revoke_audience(config, [issue.pk], reason="audience_changed")
                issue.refresh_from_db()
                if issue.publication_allowed or issue.visibility_mode != "closed":
                    raise RuntimeError("Отзыв не подтверждён")
            if decision.mode == "closed":
                self._save_access(issue, decision, ())
                models.JiraIssue.objects.filter(pk=issue.pk).update(
                    synced_at=timezone.now()
                )
        return PendingIssue(
            decision,
            recipients,
            issue.pk if issue else None,
            issue.access_version if issue else None,
            self.revision,
            self.connection_id,
        )

    @staticmethod
    def _save_access(issue, decision, recipients):
        models.JiraIssue.objects.filter(pk=issue.pk).update(
            publication_allowed=decision.publication_allowed,
            visibility_mode=decision.mode,
            audience_field_id=decision.field_id,
            audience_option_ids=list(decision.option_ids),
            audience_error=decision.error_code or "",
            owner_ref=None,
        )
        models.JiraIssueRecipient.objects.filter(issue=issue).delete()
        for user_id in recipients:
            models.JiraIssueRecipient.objects.create(
                issue=issue, module_user_id=user_id
            )

    def save(self, pending, row, source, catalog):
        decision = pending.decision
        if (
            self.connection_id != pending.connection_id
            or self.revision != pending.revision
            or source.config.project_key != decision.project_key
            or source.config.board_id != self.board_id
            or catalog.project.key != decision.project_key
        ):
            raise StaleAudience
        candidate = self.policy.evaluate(row)
        if candidate.jira_id != decision.jira_id:
            raise StaleAudience
        dto = None
        if decision.mode != "closed" or decision.error_code == "unknown_option":
            comments = (
                source.comments(row["key"])
                if source.config.comments and decision.mode != "closed"
                else ()
            )
            dto = normalize(row, catalog, self.policy, source.config, comments)
        with transaction.atomic(durable=True):
            config, issue = self._lock(decision.jira_id)
            if (
                config.project.jira_id != catalog.project.jira_id
                or (issue.pk if issue else None) != pending.pk
                or (issue.access_version if issue else None) != pending.version
                or self._resolve(candidate) != (decision, pending.recipients)
            ):
                raise StaleAudience
            created = False
            if dto:
                created = DjangoStore().upsert_issue(dto, scoped=True)
                issue = models.JiraIssue.objects.get(
                    project_id=config.project_id, jira_id=dto.jira_id
                )
                priority = row["fields"]["priority"]
                order = (
                    catalog.priorities.get(str(priority["id"])) if priority else None
                )
                models.JiraIssue.objects.filter(pk=issue.pk).update(
                    priority_order=order
                )
                self._save_access(issue, decision, pending.recipients)
            if pending.pk is not None:
                self._request(pending).delete()
            return created

    @staticmethod
    def _request(pending):
        return models.AudienceReprocessRequest.objects.filter(
            issue_id=pending.pk, access_version=pending.version
        )

    def retry(self, pending):
        if pending.pk is not None:
            self._request(pending).update(
                attempts=F("attempts") + 1,
                next_attempt_at=timezone.now() + timedelta(minutes=1),
                last_error="card_failed",
            )

    def _check_source(self, source, catalog):
        if (
            catalog.project.jira_id != self.project_jira_id
            or catalog.project.key != self.policy.project_key
            or source.config.project_key != self.policy.project_key
            or source.config.board_id != self.board_id
        ):
            raise StaleAudience

    def apply_rows(self, rows, source, catalog, *, versions=None):
        """Сначала закрываем старый доступ для всей пачки, потом читаем комментарии."""
        self._check_source(source, catalog)
        prepared = []
        results = {}
        for row in rows:
            identity = row["id"]
            if identity in results:
                raise ValueError("Повтор ID в пачке")
            version = versions[identity] if versions is not None else None
            results[identity] = "pending"
            prepared.append((self.prepare(row, expected_version=version), row))
        for pending, row in prepared:
            identity = pending.decision.jira_id
            try:
                created = self.save(pending, row, source, catalog)
            except (
                KeyError,
                ValueError,
                TypeError,
                AttributeError,
                ValidationError,
                DataError,
            ):
                self.retry(pending)
                results[identity] = "failed"
            except Exception:
                self.retry(pending)
                raise
            else:
                if pending.decision.mode == "closed":
                    results[identity] = "closed"
                else:
                    results[identity] = "created" if created else "updated"
        return results

    def process_due(self, source, catalog):
        """Одна пачка локальных перепривязок. Отсутствие задачи проверит полный обход."""
        self._check_source(source, catalog)
        due = list(
            models.AudienceReprocessRequest.objects.filter(
                connection_id=self.connection_id,
                issue__project__project_key=self.policy.project_key,
                next_attempt_at__lte=timezone.now(),
            )
            .order_by("next_attempt_at", "pk")
            .values_list("issue__jira_id", "access_version", "pk")[:50]
        )
        if not due:
            return {}
        versions = {identity: version for identity, version, _ in due}
        ids = {identity: pk for identity, _, pk in due}
        results = {}
        for rows, missing in source.bulk_issues(
            versions, extra_fields=self.policy.field_ids
        ):
            results.update(self.apply_rows(rows, source, catalog, versions=versions))
            for identity in missing:
                models.AudienceReprocessRequest.objects.filter(
                    pk=ids[identity], access_version=versions[identity]
                ).update(
                    attempts=F("attempts") + 1,
                    next_attempt_at=timezone.now() + timedelta(minutes=10),
                    last_error="not_found",
                )
                results[identity] = "not_found"
        return results
