import pytest
from django.apps import apps
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone


@pytest.mark.django_db(transaction=True)
def test_initial_and_audience_migrations_preserve_data_and_close_legacy_access():
    executor = MigrationExecutor(connection)
    leaves = executor.loader.graph.leaf_nodes()
    tables = {
        m._meta.db_table for m in apps.get_app_config("jira_integration").get_models()
    }
    try:
        executor.migrate([("jira_queue", None), ("jira_integration", None)])
        assert tables.isdisjoint(connection.introspection.table_names())
        executor = MigrationExecutor(connection)
        old_target = [("jira_integration", "0001_initial")]
        executor.migrate(old_target)
        old_apps = executor.loader.project_state(old_target).apps
        initial_tables = {
            m._meta.db_table
            for m in old_apps.get_app_config("jira_integration").get_models()
        }
        assert len(initial_tables) == 11
        assert initial_tables <= set(connection.introspection.table_names())
        project = old_apps.get_model("jira_integration", "JiraProject").objects.create(
            jira_id="legacy",
            project_key="OLD",
            name="Legacy",
            is_enabled=True,
        )
        status = old_apps.get_model("jira_integration", "JiraStatus").objects.create(
            jira_id="todo",
            name="To do",
            category="todo",
        )
        issue = old_apps.get_model("jira_integration", "JiraIssue").objects.create(
            jira_id="legacy",
            issue_key="OLD-1",
            project=project,
            status=status,
            owner_ref="old-owner",
            summary="Preserve",
            issue_type="Task",
            updated_jira=timezone.now(),
            synced_at=timezone.now(),
        )
        run = old_apps.get_model("jira_integration", "JiraSyncRun").objects.create(
            source="rest",
            mode="full",
            status="success",
        )
        executor = MigrationExecutor(connection)
        executor.migrate(leaves)
        from jira_integration.models import (
            JiraIssue,
            JiraSyncRun,
            ProjectMembership,
            ProjectSyncConfig,
        )

        current = JiraIssue.objects.get(pk=issue.pk)
        assert current.summary == "Preserve"
        assert current.owner_ref == "old-owner"
        assert current.visibility_mode == "closed"
        assert current.publication_allowed is False
        assert current.recipients.count() == 0
        assert ProjectMembership.objects.count() == 0
        assert ProjectSyncConfig.objects.count() == 0
        assert JiraSyncRun.objects.get(pk=run.pk).connection_id is None
        assert tables <= set(connection.introspection.table_names())
    finally:
        MigrationExecutor(connection).migrate(leaves)


@pytest.mark.django_db(transaction=True)
def test_upgrade_rejects_multiple_active_sprints_without_rewriting_them():
    executor = MigrationExecutor(connection)
    leaves = executor.loader.graph.leaf_nodes()
    old_target = [("jira_integration", "0001_initial")]
    executor.migrate(old_target)
    old_apps = executor.loader.project_state(old_target).apps
    project_model = old_apps.get_model("jira_integration", "JiraProject")
    sprint_model = old_apps.get_model("jira_integration", "JiraSprint")
    project = project_model.objects.create(
        jira_id="conflict", project_key="CONFLICT", name="Conflict"
    )
    for key in ("one", "two"):
        sprint_model.objects.create(
            jira_id=key, project=project, name=key, state="active"
        )
    try:
        with pytest.raises(RuntimeError, match="один активный спринт"):
            MigrationExecutor(connection).migrate(leaves)
        assert sprint_model.objects.filter(project=project, state="active").count() == 2
    finally:
        sprint_model.objects.filter(project=project).delete()
        MigrationExecutor(connection).migrate(leaves)
