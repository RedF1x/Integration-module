import pytest
from django.db import connection, transaction

from jira_integration.audience import revoke_audience
from jira_integration.models import JiraIssue, JiraIssueRecipient, ProjectSyncConfig

pytestmark = pytest.mark.django_db(transaction=True)


def test_project_row_lock_does_not_lock_other_connections(world):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL row locks")
    import psycopg

    _, _, configs, _ = world
    with psycopg.connect(
        **connection.get_connection_params(), autocommit=True
    ) as other:
        with transaction.atomic():
            ProjectSyncConfig.objects.select_for_update().get(pk=configs["ALPHA"].pk)
            with other.cursor() as cursor:
                with pytest.raises(psycopg.errors.LockNotAvailable):
                    cursor.execute(
                        "SELECT id FROM jira_project_sync_config WHERE id=%s FOR UPDATE NOWAIT",
                        [configs["ALPHA"].pk],
                    )
                cursor.execute(
                    "SELECT id FROM jira_project_sync_config WHERE id=%s FOR UPDATE NOWAIT",
                    [configs["BETA"].pk],
                )
                assert cursor.fetchone()[0] == configs["BETA"].pk


def test_committed_revocation_is_visible_during_failed_card_transaction(world):
    if connection.vendor != "postgresql":
        pytest.skip("Independent PostgreSQL transaction")
    import psycopg

    people, _, configs, issue = world
    obj = issue(mode="selected", options=["person"], recipients=("anna",))
    revoke_audience(configs["ALPHA"], [obj.pk], reason="audience_changed")
    with psycopg.connect(
        **connection.get_connection_params(), autocommit=True
    ) as other:
        with pytest.raises(RuntimeError), transaction.atomic():
            ProjectSyncConfig.objects.select_for_update().get(pk=configs["ALPHA"].pk)
            JiraIssue.objects.filter(pk=obj.pk).update(
                publication_allowed=True, visibility_mode="selected"
            )
            JiraIssueRecipient.objects.create(issue=obj, module_user=people["ilya"])
            with other.cursor() as cursor:
                cursor.execute(
                    "SELECT publication_allowed, visibility_mode FROM jira_issue WHERE id=%s",
                    [obj.pk],
                )
                assert cursor.fetchone() == (False, "closed")
                cursor.execute(
                    "SELECT COUNT(*) FROM jira_issue_recipient WHERE issue_id=%s",
                    [obj.pk],
                )
                assert cursor.fetchone()[0] == 0
            raise RuntimeError("write failure")
    obj.refresh_from_db()
    assert not obj.publication_allowed
    assert not obj.recipients.exists()
