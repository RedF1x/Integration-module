import json
from contextlib import nullcontext
from dataclasses import replace
from io import StringIO
from unittest.mock import Mock

import pytest
from django.core.management import CommandError, call_command
from django.db import connection
from django.test import Client
from django.utils import timezone

from jira_integration.models import (
    AudienceOptionBinding,
    AudienceReprocessRequest,
    BoardStatusOrder,
    JiraIssue,
    JiraProject,
    JiraSprint,
    JiraSyncRun,
    ModuleUser,
    ProjectMembership,
    ProjectSyncConfig,
)
from jira_integration.queueing import tasks
from jira_integration.queueing.models import ProjectSyncCursor
from jira_integration.sources.config import DataConfig
from jira_integration.sources.http import RetryLater
from jira_integration.sync import projects
from jira_integration.sync.audience_writer import AudienceWriter, StaleAudience
from jira_integration.sync.django_store import DjangoStore
from jira_integration.sync.locking import SyncBusy

from .conftest import RAW

pytestmark = pytest.mark.django_db(transaction=True)


def setup_team(model):
    project = JiraProject.objects.create(
        project_key="SCRUM", name="Demo", jira_id="10000", is_enabled=True
    )
    cfg = ProjectSyncConfig.objects.create(
        project=project,
        board_id=1,
        audience_field_id="customfield_10079",
        team_option_id="10020",
    )
    users = []
    for i in range(1, 4):
        user = ModuleUser.objects.create(
            user=model.objects.create_user(username=f"user{i}"),
            role="intern",
            is_active=True,
        )
        ProjectMembership.objects.create(project=project, module_user=user)
        AudienceOptionBinding.objects.create(
            connection=cfg, option_id=str(10020 + i), module_user=user
        )
        users.append(user)
    cfg.refresh_from_db()
    return cfg, users


def card(*ids):
    row = json.loads((RAW / "issue_active.json").read_text(encoding="utf-8"))
    row["fields"]["assignee"] = None
    row["fields"]["customfield_10079"] = [{"id": i} for i in ids]
    return row


def access(users, key="SCRUM-5"):
    result = []
    for profile in users:
        client = Client()
        client.force_login(profile.user)
        response = client.get(f"/jira/api/issues/{key}/")
        assert client.get(f"/jira/issues/{key}/").status_code == response.status_code
        assert b"customfield_10079" not in response.content
        result.append(response.status_code)
    return result


@pytest.fixture
def setup(django_user_model, raw_source, monkeypatch):
    cfg, users = setup_team(django_user_model)
    if connection.vendor == "sqlite":
        monkeypatch.setattr(projects, "sync_lock", lambda pk: nullcontext())
    raw_source.issue_page = Mock(return_value=([card("10021", "10022")], None))
    return cfg, users, raw_source


def complete(cfg, source, mode="full"):
    more = projects.project_step(cfg.pk, source, mode=mode)
    for _ in range(12):
        if not more:
            return cfg.sync_runs.latest("pk")
        more = projects.project_step(cfg.pk, source)
    pytest.fail("Не закончился обход")


def test_sync_access_and_unpublish(setup):
    cfg, users, source = setup
    assert complete(cfg, source).created_count == 1
    assert access(users) == [200, 200, 404]
    assert BoardStatusOrder.objects.filter(connection=cfg).exists()
    assert complete(cfg, source).updated_count == 1
    assert JiraIssue.objects.count() == 1
    source.issue_page.return_value = ([card("10020")], None)
    complete(cfg, source, "incremental")
    assert access(users) == [200, 200, 200]
    ProjectMembership.objects.filter(module_user=users[2]).delete()
    assert access(users) == [200, 200, 404]
    denied = card("10020")
    denied["fields"]["labels"] = []
    source.issue_page.return_value = ([denied], None)
    complete(cfg, source, "incremental")
    assert access(users) == [404, 404, 404]
    assert not JiraIssue.objects.get().publication_allowed


def test_preview_uses_real_bindings_without_writes(setup, monkeypatch):
    cfg, users, source = setup
    source.raw_issues = Mock(return_value=[card("10021"), card("99999")])
    monkeypatch.setattr(
        "jira_integration.management.commands.sync_jira.get_source",
        lambda connection: source,
    )
    out = StringIO()
    call_command("sync_jira", "--full", "--dry-run", "--project", "SCRUM", stdout=out)
    assert "selected=1 closed=1" in out.getvalue()
    assert not JiraSyncRun.objects.exists() and not JiraIssue.objects.exists()
    assert not ProjectSyncCursor.objects.exists()


def test_legacy_fixture_cannot_close_project(setup):
    cfg, users, source = setup
    complete(cfg, source)
    with pytest.raises(CommandError, match="JIRA_SOURCE=rest"):
        call_command("sync_jira", "--full", "--project", "SCRUM")
    assert access(users) == [200, 200, 404]


def test_no_cross_source_first_sync_or_incremental(setup):
    cfg, _, source = setup
    with pytest.raises(ValueError):
        complete(cfg, source, "incremental")
    JiraSyncRun.objects.create(source="rest", mode="full", status="success")
    with pytest.raises(ValueError):
        complete(cfg, source)
    assert not cfg.sync_runs.exists()


def test_no_cleanup_after_partial_verification(setup):
    cfg, users, source = setup
    complete(cfg, source)
    source.issue_page.return_value = ([], None)

    def aborted(*args, **kwargs):
        yield [], {"10004"}
        raise ValueError

    source.bulk_issues = aborted
    with pytest.raises(RuntimeError):
        complete(cfg, source)
    assert JiraIssue.objects.exists() and cfg.sync_runs.latest("pk").status == "failed"
    assert access(users) == [404, 404, 404]
    source.issue_page.return_value = ([card("10021")], None)
    complete(cfg, source)
    assert access(users) == [200, 404, 404]


def test_binding_change_reprocessed_without_jira_edit(setup):
    cfg, users, source = setup
    complete(cfg, source)
    binding = cfg.option_bindings.get(option_id="10021")
    binding.module_user = users[2]
    binding.save()
    assert access(users) == [404, 404, 404]
    source.issue_page.return_value = ([], None)
    source.bulk_issues = Mock(return_value=[([card("10021", "10022")], set())])
    complete(cfg, source, "incremental")
    assert access(users) == [404, 200, 200]
    assert not AudienceReprocessRequest.objects.exists()


def test_stale_card_after_binding_change(setup):
    cfg, users, source = setup
    complete(cfg, source)
    writer = AudienceWriter(cfg)
    row = card("10021", "10022")
    pending = writer.prepare(row)
    cfg.option_bindings.get(option_id="10021").delete()
    with pytest.raises(StaleAudience):
        writer.save(pending, row, source, source.catalog())
    assert access(users) == [404, 404, 404]
    assert AudienceReprocessRequest.objects.exists()


def test_save_failure_keeps_revocation(setup, monkeypatch):
    cfg, users, source = setup
    complete(cfg, source)
    source.issue_page.return_value = ([card("10023")], None)
    monkeypatch.setattr(DjangoStore, "upsert_issue", Mock(side_effect=ValueError()))
    assert complete(cfg, source, "incremental").status == "failed"
    assert access(users) == [404, 404, 404]
    assert AudienceReprocessRequest.objects.get().attempts == 1


def test_unknown_then_bound(setup):
    cfg, users, source = setup
    source.issue_page.return_value = ([card("10021", "99999")], None)
    complete(cfg, source)
    assert access(users) == [404, 404, 404]
    assert JiraIssue.objects.get().audience_error == "unknown_option"
    AudienceOptionBinding.objects.create(
        connection=cfg, option_id="99999", module_user=users[2]
    )
    assert AudienceReprocessRequest.objects.exists()
    complete(cfg, source)
    assert access(users) == [200, 404, 200]


def test_full_deletion_only_after_verification(setup):
    cfg, users, source = setup
    complete(cfg, source)
    source.issue_page.return_value = ([], None)
    source.bulk_issues = Mock(return_value=[([], {"10004"})])
    complete(cfg, source, "incremental")
    assert JiraIssue.objects.exists()
    assert projects.project_step(cfg.pk, source, mode="full")
    assert projects.project_step(cfg.pk, source)
    assert JiraIssue.objects.exists()
    assert not projects.project_step(cfg.pk, source)
    assert not JiraIssue.objects.exists()
    assert cfg.sync_runs.latest("pk").deleted_count == 1


def test_failed_full_preserves_data_and_watermark(setup):
    cfg, users, source = setup
    complete(cfg, source)
    mark = ProjectSyncCursor.objects.get().watermark
    source.issue_page.return_value = ([], None)
    source.bulk_issues = Mock(return_value=[])
    with pytest.raises(RuntimeError):
        complete(cfg, source)
    assert (
        JiraIssue.objects.exists() and ProjectSyncCursor.objects.get().watermark == mark
    )


def test_parallel_projects_and_retry(setup, monkeypatch):
    cfg, users, source = setup
    source.issue_page.side_effect = RetryLater(120)
    assert not projects.project_step(cfg.pk, source)
    other = ProjectSyncConfig.objects.create(
        project=JiraProject.objects.create(
            project_key="BETA", name="Beta", jira_id="20000", is_enabled=True
        ),
        board_id=2,
        audience_field_id=cfg.audience_field_id,
        team_option_id="10020",
    )
    ProjectMembership.objects.create(project=other.project, module_user=users[2])
    AudienceOptionBinding.objects.create(
        connection=other, option_id="10021", module_user=users[2]
    )
    catalog = source.catalog()
    beta = Mock(config=DataConfig("BETA", 2), kind="mock")
    beta.catalog.return_value = replace(
        catalog,
        project=replace(catalog.project, key="BETA", jira_id="20000"),
        sprints={},
    )
    row = card("10021")
    row["id"], row["key"] = "30005", "BETA-5"
    row["fields"]["project"]["key"] = "BETA"
    row["fields"][catalog.sprint_field] = None
    beta.issue_page.return_value = ([row], None)
    assert complete(other, beta).status == "success"
    assert access(users, "BETA-5") == [404, 404, 200]
    state = ProjectSyncCursor.objects.get(connection=cfg)
    assert (
        state.retry_count == 1
        and state.run.status == "running"
        and state.next_due > timezone.now()
    )
    source.issue_page.side_effect = None
    state.next_due = timezone.now()
    state.save()
    assert complete(cfg, source, None).status == "success"
    assert access(users) == [200, 200, 404]
    assert JiraIssue.objects.count() == 2
    assert ProjectSyncCursor.objects.count() == 2
    assert all(c.sync_runs.count() == 1 for c in (cfg, other))


def test_manual_and_page_continuation(setup, monkeypatch):
    cfg, users, source = setup
    source.issue_page.side_effect = [([card("10021")], "next"), ([], None)]
    assert projects.project_step(cfg.pk, source)
    with pytest.raises(SyncBusy):
        projects.project_step(cfg.pk, source, mode="full")
    assert complete(cfg, source, None).status == "success"
    assert source.issue_page.call_args.args[2] == "next"
    source.issue_page.side_effect = None
    monkeypatch.setattr(
        "jira_integration.management.commands.sync_jira.get_source",
        lambda connection: source,
    )
    call_command("sync_jira", "--project", "SCRUM", "--incremental")
    assert cfg.sync_runs.latest("pk").mode == "incremental"


def test_replacing_sprint_and_rejecting_shared_sprint(setup):
    cfg, _, source = setup
    JiraSprint.objects.create(
        project=cfg.project, jira_id="8888", name="Old", state="active"
    )
    projects.refresh_catalog(cfg, source.catalog())
    assert JiraSprint.objects.get(jira_id="8888").state == "closed"
    other = JiraProject.objects.create(
        project_key="BETA", name="Beta", jira_id="20000", is_enabled=True
    )
    active = JiraSprint.objects.get(state="active")
    active.project = other
    active.save()
    with pytest.raises(ValueError):
        projects.refresh_catalog(cfg, source.catalog())
    active.refresh_from_db()
    assert active.project == other


def test_worker_queues_only_enabled_connections(setup, monkeypatch):
    cfg, users, source = setup
    send = Mock()
    monkeypatch.setattr(tasks, "enqueue", send)
    tasks.sync_page()
    send.assert_called_once_with(cfg.pk)
    monkeypatch.setattr(tasks, "worker_source", lambda *a: source)
    tasks.sync_project_page(connection_id=cfg.pk)
    tasks.sync_project_page(connection_id=cfg.pk)
    assert cfg.sync_runs.get().status == "success"
    send.reset_mock()
    cfg.project.is_enabled = False
    cfg.project.save()
    tasks.sync_page()
    tasks.sync_project_page(connection_id=cfg.pk)
    send.assert_not_called()
