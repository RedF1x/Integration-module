"""Один шаг синхронизации одного подключения. HTTP выполняется вне транзакций."""

from collections import Counter
from datetime import timedelta
from hashlib import sha256

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from jira_integration.models import (
    BoardStatusOrder,
    JiraFieldDef,
    JiraIssue,
    JiraIssueRecipient,
    JiraSprint,
    JiraStatus,
    JiraSyncRun,
    ProjectSyncConfig,
)
from jira_integration.policy.rules import Field
from jira_integration.queueing.models import ProjectSyncCursor
from jira_integration.sources.http import InvalidCursor, JiraUnavailable, RetryLater

from .audience_writer import AudienceWriter, StaleAudience
from .django_store import _upsert_sprint
from .locking import SyncBusy, sync_lock
from .paged import _finish, _record_errors


def _check_revision(cfg):
    latest = ProjectSyncConfig.objects.select_for_update().get(pk=cfg.pk)
    if (
        latest.audience_revision != cfg.audience_revision
        or not latest.project.is_enabled
        or latest.project.jira_id != cfg.project.jira_id
        or latest.project.project_key != cfg.project.project_key
    ):
        raise StaleAudience


@transaction.atomic
def refresh_catalog(cfg, catalog):
    _check_revision(cfg)
    if (cfg.project.jira_id, cfg.project.project_key) != (
        catalog.project.jira_id,
        catalog.project.key,
    ):
        raise ValueError("Подключение не соответствует проекту Jira")
    active = [s.jira_id for s in catalog.sprints.values() if s.state == "active"]
    JiraSprint.objects.filter(project=cfg.project, state="active").exclude(
        jira_id__in=active
    ).update(state="closed")
    for sprint in catalog.sprints.values():
        _upsert_sprint(sprint, cfg.project)
    orders = []
    for status in sorted(catalog.statuses.values(), key=lambda item: item.jira_id):
        obj, _ = JiraStatus.objects.update_or_create(
            jira_id=status.jira_id,
            defaults={"name": status.name, "category": status.category},
        )
        if status.jira_id in catalog.positions:
            orders.append(
                BoardStatusOrder(
                    connection=cfg,
                    status=obj,
                    position=catalog.positions[status.jira_id],
                )
            )
    BoardStatusOrder.objects.filter(connection=cfg).delete()
    BoardStatusOrder.objects.bulk_create(orders)


def _start(state, cfg, source, now, interval, mode):
    if mode == "incremental" and not (state.last_full and state.watermark):
        raise ValueError("Сначала выполните полный обход этого проекта")
    if mode is None:
        full = (
            not state.last_full
            or not state.watermark
            or now >= state.last_full + timedelta(seconds=interval)
        )
        mode = "full" if full else "incremental"
    run = JiraSyncRun.objects.create(connection=cfg, source=source.kind, mode=mode)
    state.phase = "search"
    state.run = run
    state.page_token = ""
    state.token_hashes = []
    state.cursor_restarts = state.reconcile_pk = state.retry_count = 0
    state.last_error = ""
    state.next_due = now
    state.save()


def _verify(state, source, writer, catalog):
    run = state.run
    batch = dict(
        JiraIssue.objects.filter(
            project_id=state.connection.project_id,
            synced_at__lt=run.started_at,
            pk__gt=state.reconcile_pk,
        )
        .order_by("pk")
        .values_list("jira_id", "pk")[:50]
    )
    if not batch:
        return {}, None
    results = {}
    remaining = set(batch)
    for rows, missing in source.bulk_issues(
        batch, extra_fields=writer.policy.field_ids
    ):
        ids = [r["id"] for r in rows] + list(missing)
        if len(set(ids)) != len(ids) or not remaining.issuperset(ids):
            raise ValueError("Некорректная сверка")
        remaining.difference_update(ids)
        results.update(writer.apply_rows(rows, source, catalog))
        # Пропуск bulkfetch ещё ничего не значит. Источник отдельно подтверждает 404.
        if missing:
            with transaction.atomic():
                _check_revision(state.connection)
                absent = JiraIssue.objects.select_for_update().filter(
                    project_id=state.connection.project_id,
                    jira_id__in=missing,
                    synced_at__lt=run.started_at,
                )
                pks = list(absent.values_list("pk", flat=True))
                absent.update(
                    visibility_mode="closed",
                    publication_allowed=False,
                    audience_error="missing_in_jira",
                    access_version=F("access_version") + 1,
                    owner_ref=None,
                )
                JiraIssueRecipient.objects.filter(issue_id__in=pks).delete()
    if remaining:
        raise ValueError("Неполная сверка")
    return results, max(batch.values())


def _page(state, source, poll):
    cfg, run = state.connection, state.run
    fields = [
        Field(f.jira_field_id, f.purpose, f.value_type)
        for f in JiraFieldDef.objects.filter(
            is_enabled=True, purpose="display"
        ).exclude(
            jira_field_id__in=ProjectSyncConfig.objects.values("audience_field_id")
        )
    ]
    writer = AudienceWriter(cfg, fields)
    first = state.phase == "search" and not state.page_token
    if first:
        source.reset()
    catalog = source.catalog()
    writer._check_source(source, catalog)
    results = {}
    token = last = None
    if first:
        refresh_catalog(cfg, catalog)
    if state.phase == "verify":
        if run.mode != "full":
            raise ValueError("Сверка только после полного поиска")
        results, last = _verify(state, source, writer, catalog)
    else:
        since = until = None
        if run.mode == "incremental":
            since = state.watermark - timedelta(seconds=source.config.overlap_seconds)
            until = run.started_at.replace(second=0, microsecond=0)
        rows, token = source.issue_page(
            since, until, state.page_token or None, extra_fields=writer.policy.field_ids
        )
        if token:
            digest = sha256(token.encode()).hexdigest()
            if digest in state.token_hashes:
                raise ValueError("Повтор курсора")
            state.token_hashes.append(digest)
        results.update(writer.apply_rows(rows, source, catalog))
        if first and run.mode == "incremental":
            results.update(writer.process_due(source, catalog))

    with transaction.atomic():
        _check_revision(cfg)
        state.retry_count = 0
        state.last_error = ""
        counts = Counter(results.values())
        run.created_count += counts["created"]
        run.updated_count += counts["updated"]
        run.save(update_fields=["created_count", "updated_count"])
        _record_errors(run, [key for key, v in results.items() if v == "failed"])
        if state.phase == "verify":
            if last is None:
                if not run.failed_count:
                    gone = JiraIssue.objects.filter(
                        project=cfg.project,
                        synced_at__lt=run.started_at,
                        audience_error="missing_in_jira",
                        visibility_mode="closed",
                    )
                    run.deleted_count = gone.count()
                    gone.delete()
                    run.save(update_fields=["deleted_count"])
                return _finish(state, poll)
            state.reconcile_pk = last
        elif token:
            state.page_token = token
        elif run.mode == "full" and not run.failed_count:
            state.phase = "verify"
            state.page_token = ""
            state.token_hashes = []
        else:
            return _finish(state, poll)
        state.save()
    return True


def project_step(
    connection_id, source, *, poll_seconds=60, reconcile_seconds=3600, mode=None
):
    """Ручной режим разрешён только при старте. Продолжение берёт режим из журнала."""
    if (
        mode not in (None, "full", "incremental")
        or min(poll_seconds, reconcile_seconds) < 1
    ):
        raise ValueError("Некорректный режим")
    with sync_lock(connection_id):
        now = timezone.now()
        with transaction.atomic():
            cfg = ProjectSyncConfig.objects.select_for_update().get(pk=connection_id)
            if not cfg.project.is_enabled:
                return False
            if (
                source.kind not in ("mock", "rest")
                or JiraSyncRun.objects.exclude(source=source.kind).exists()
                or (source.config.project_key, source.config.board_id)
                != (cfg.project.project_key, cfg.board_id)
            ):
                raise ValueError("Проверьте источник и подключение")
            state, _ = ProjectSyncCursor.objects.get_or_create(
                connection=cfg, defaults={"next_due": now}
            )
            state.connection = cfg
            if mode and state.run_id:
                raise SyncBusy("Проход этого проекта уже идёт")
            if not mode and now < state.next_due:
                return False
            if not state.run_id:
                _start(state, cfg, source, now, reconcile_seconds, mode)
            elif (
                state.run.connection_id != cfg.pk
                or state.run.source != source.kind
                or state.run.status != "running"
                or state.phase not in ("search", "verify")
            ):
                raise ValueError("Несовместимый курсор")
        try:
            return _page(state, source, poll_seconds)
        except (RetryLater, JiraUnavailable) as exc:
            delay = max(1, exc.seconds) if isinstance(exc, RetryLater) else poll_seconds
            state.next_due = timezone.now() + timedelta(seconds=delay)
            state.retry_count += 1
            state.last_error = type(exc).__name__
            state.save(update_fields=["next_due", "retry_count", "last_error"])
            return False
        except Exception as exc:
            code = type(exc).__name__
            if (
                isinstance(exc, InvalidCursor)
                and state.page_token
                and not state.cursor_restarts
            ):
                state.cursor_restarts = 1
                state.page_token = ""
                state.token_hashes = []
                state.save(
                    update_fields=["cursor_restarts", "page_token", "token_hashes"]
                )
                return True
            with transaction.atomic():
                JiraSyncRun.objects.filter(pk=state.run_id, connection=cfg).update(
                    finished_at=timezone.now(),
                    status="failed",
                    failed_count=F("failed_count") + 1,
                    error_code=code,
                )
                ProjectSyncCursor.objects.filter(pk=cfg.pk).update(
                    phase="idle",
                    run=None,
                    last_error=code,
                    next_due=timezone.now() + timedelta(seconds=poll_seconds),
                )
            raise RuntimeError(f"Ошибка синхронизации проекта ({code})") from None
