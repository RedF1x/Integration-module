import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone


class ProjectLookup(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    key = models.CharField(max_length=64)
    created = models.DateTimeField(default=timezone.now, db_index=True)
    result = models.JSONField(null=True)
    error = models.TextField(blank=True)


class SyncCursor(models.Model):
    source = models.CharField(primary_key=True, max_length=4)
    run = models.ForeignKey(
        "jira_integration.JiraSyncRun", null=True, on_delete=models.SET_NULL
    )
    watermark = models.DateTimeField(null=True)
    last_full = models.DateTimeField(null=True)
    next_due = models.DateTimeField(default=timezone.now)
    phase = models.CharField(max_length=8, default="idle")
    page_token = models.TextField(default="", blank=True)
    token_hashes = models.JSONField(default=list)
    cursor_restarts = models.PositiveSmallIntegerField(default=0)
    reconcile_pk = models.PositiveBigIntegerField(default=0)


class ProjectSyncCursor(models.Model):
    """New project runner state; the legacy source cursor is not transferred."""

    connection = models.OneToOneField(
        "jira_integration.ProjectSyncConfig",
        primary_key=True,
        on_delete=models.CASCADE,
        related_name="cursor",
    )
    run = models.ForeignKey(
        "jira_integration.JiraSyncRun",
        null=True,
        on_delete=models.SET_NULL,
    )
    watermark = models.DateTimeField(null=True)
    last_full = models.DateTimeField(null=True)
    next_due = models.DateTimeField(default=timezone.now)
    phase = models.CharField(max_length=8, default="idle")
    page_token = models.TextField(default="", blank=True)
    token_hashes = models.JSONField(default=list)
    cursor_restarts = models.PositiveSmallIntegerField(default=0)
    reconcile_pk = models.PositiveBigIntegerField(default=0)
    retry_count = models.PositiveIntegerField(default=0)
    last_error = models.CharField(max_length=64, default="", blank=True)
