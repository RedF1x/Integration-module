from datetime import timedelta
from functools import lru_cache

from django.conf import settings
from django.utils import timezone
from procrastinate.contrib.django import app
from procrastinate.exceptions import AlreadyEnqueued

from jira_integration.models import ProjectSyncConfig
from jira_integration.sources import get_source
from jira_integration.sources.rest_source import RestSource
from jira_integration.sync.locking import SyncBusy
from jira_integration.sync.projects import project_step

from .models import ProjectLookup, ProjectSyncCursor


@lru_cache(maxsize=128)
def worker_source(connection_id, project_key, board_id):
    cfg = ProjectSyncConfig.objects.get(
        pk=connection_id, project__project_key=project_key, board_id=board_id
    )
    source = get_source(connection=cfg)
    if isinstance(source, RestSource):
        source.http.defer_rate_limits = True
    return source


def enqueue(connection_id, next_due=None):
    try:
        sync_project_page.configure(
            queueing_lock=f"jira-project-{connection_id}", schedule_at=next_due
        ).defer(connection_id=connection_id)
    except AlreadyEnqueued:
        pass


@app.periodic(cron="* * * * *")
@app.task(queue="jira", queueing_lock="jira-read-step")
def sync_page(timestamp=None):
    """Запускает новые подключения и восстанавливает потерянные задания."""
    ProjectLookup.objects.filter(
        created__lt=timezone.now() - timedelta(minutes=15)
    ).delete()
    for pk in (
        ProjectSyncConfig.objects.filter(project__is_enabled=True)
        .exclude(cursor__next_due__gt=timezone.now())
        .order_by("pk")
        .values_list("pk", flat=True)
    ):
        enqueue(pk)


@app.task(queue="jira")
def sync_project_page(connection_id):
    cfg = (
        ProjectSyncConfig.objects.select_related("project")
        .filter(pk=connection_id, project__is_enabled=True)
        .first()
    )
    if not cfg:
        return
    source = worker_source(cfg.pk, cfg.project.project_key, cfg.board_id)
    try:
        more = project_step(
            cfg.pk,
            source,
            poll_seconds=settings.JIRA_SYNC_INTERVAL_SEC,
            reconcile_seconds=settings.JIRA_RECONCILE_INTERVAL_SEC,
        )
    except SyncBusy:
        return
    next_due = (
        None
        if more
        else ProjectSyncCursor.objects.filter(pk=cfg.pk)
        .values_list("next_due", flat=True)
        .first()
    )
    if more or next_due:
        enqueue(cfg.pk, next_due)


@app.task(queue="jira")
def lookup_project(lookup_id):
    from jira_integration.sources.project_lookup import LookupProblem, lookup

    pending = ProjectLookup.objects.filter(
        pk=lookup_id,
        result__isnull=True,
        error="",
        owner__is_superuser=True,
        owner__is_active=True,
        owner__is_staff=True,
        created__gt=timezone.now() - timedelta(minutes=15),
    )
    request = pending.first()
    if not request:
        return
    try:
        result = lookup(request.key)
    except LookupProblem as exc:
        pending.update(error=str(exc))
    else:
        pending.update(result=result)
