from datetime import timedelta

import pytest
from django.contrib import admin
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.http import Http404
from django.urls import reverse
from django.utils import timezone

from jira_integration.audience import revoke_audience
from jira_integration.models import (
    AudienceOptionBinding,
    AudienceReprocessRequest,
    BoardStatusOrder,
    JiraFieldDef,
    JiraIssue,
    JiraIssueLink,
    JiraIssueRecipient,
    JiraProject,
    JiraSprint,
    JiraStatus,
    JiraSyncRun,
    ModuleUser,
    ProjectMembership,
    ProjectSyncConfig,
)
from jira_integration.queueing.models import ProjectSyncCursor
from jira_integration.selectors import (
    available_projects_for,
    get_board,
    get_issue,
    visible_issues_for,
)

pytestmark = pytest.mark.django_db


def test_team_membership_is_live_and_assignee_is_not_required(world):
    people, projects, _, issue = world
    alpha, beta = issue(), issue("BETA-1")
    assert get_issue(people["anna"].user, alpha.issue_key) == alpha
    assert get_issue(people["ilya"].user, alpha.issue_key) == alpha
    with pytest.raises(Http404):
        get_issue(people["masha"].user, alpha.issue_key)
    ProjectMembership.objects.filter(
        project=projects["ALPHA"], module_user=people["anna"]
    ).delete()
    assert list(visible_issues_for(people["anna"].user)) == [beta]
    ProjectMembership.objects.create(
        project=projects["ALPHA"], module_user=people["masha"]
    )
    assert get_issue(people["masha"].user, alpha.issue_key) == alpha


def test_selected_requires_membership_and_recipient(world):
    people, _, _, issue = world
    obj = issue(
        mode="selected", options=["one", "two"], recipients=("anna", "ilya", "masha")
    )
    assert get_issue(people["anna"].user, obj.issue_key) == obj
    assert get_issue(people["ilya"].user, obj.issue_key) == obj
    with pytest.raises(Http404):
        get_issue(people["masha"].user, obj.issue_key)
    JiraIssueRecipient.objects.filter(issue=obj, module_user=people["ilya"]).delete()
    with pytest.raises(Http404):
        get_issue(people["ilya"].user, obj.issue_key)


@pytest.mark.parametrize(
    "mode,published",
    [
        ("closed", True),
        ("closed", False),
        ("team", False),
        ("selected", False),
        ("selected", True),
    ],
)
def test_closed_or_missing_grants_never_fall_back_to_owner(world, mode, published):
    people, _, _, issue = world
    people["anna"].owner_ref = "old-owner"
    people["anna"].save()
    issue(mode=mode, published=published, owner_ref="old-owner", options=[])
    assert not visible_issues_for(people["anna"].user).exists()


@pytest.mark.parametrize(
    "reason", ["profile", "user", "role", "project", "field", "connection"]
)
def test_inactive_or_stale_access_is_denied(world, reason):
    people, projects, configs, issue = world
    obj = issue()
    person = people["anna"]
    if reason == "profile":
        ModuleUser.objects.filter(pk=person.pk).update(is_active=False)
    elif reason == "user":
        person.user.is_active = False
        person.user.save()
    elif reason == "role":
        ModuleUser.objects.filter(pk=person.pk).update(role="staff")
    elif reason == "project":
        JiraProject.objects.filter(pk=projects["ALPHA"].pk).update(is_enabled=False)
    elif reason == "field":
        JiraIssue.objects.filter(pk=obj.pk).update(audience_field_id="old-field")
    else:
        configs["ALPHA"].delete()
    with pytest.raises(Http404):
        get_issue(person.user, obj.issue_key)


def test_project_list_includes_empty_project_without_leaking_other_teams(world, client):
    people, _, _, _ = world
    client.force_login(people["anna"].user)
    response = client.get(reverse("jira_integration:api_projects"))
    assert response.status_code == 200
    assert response.json() == {
        "results": [
            {"project_key": key, "name": key} for key in ("ALPHA", "BETA", "EMPTY")
        ]
    }
    assert list(
        available_projects_for(people["ilya"].user).values_list(
            "project_key", flat=True
        )
    ) == ["ALPHA"]


@pytest.mark.parametrize(
    "route", ["api_board", "api_backlog", "api_backlog_filters", "api_status"]
)
def test_project_endpoints_fail_closed_and_require_selection(world, client, route):
    people, _, _, _ = world
    client.force_login(people["anna"].user)
    url = reverse(f"jira_integration:{route}")
    assert client.get(url).json()["error"] == "project_required"
    for key in ("GAMMA", "MISSING"):
        response = client.get(url, {"project_key": key})
        assert response.status_code == 404
        assert response.json()["error"] == "not_found"
    assert client.get(url, {"project_key": "EMPTY"}).status_code == 200
    assert client.get(url, {"project_key": ""}).status_code == 400
    assert client.get(url, {"project_key": ["ALPHA", "BETA"]}).status_code == 400
    client.force_login(people["ilya"].user)
    assert client.get(url).status_code == 200


def test_backlog_filters_counts_and_links_are_scoped(world, client):
    people, _, _, issue = world
    source = issue()
    beta = issue("BETA-1")
    gamma = issue("GAMMA-1")
    beta.issue_type = "BetaOnly"
    beta.save()
    for target in (beta, gamma):
        JiraIssueLink.objects.create(
            from_issue=source,
            to_key=target.issue_key,
            link_type="relates",
            direction="outward",
        )
    client.force_login(people["anna"].user)
    response = client.get(
        reverse("jira_integration:api_backlog"), {"project_key": "ALPHA"}
    )
    assert response.json()["count"] == 1
    assert [card["key"] for card in response.json()["results"]] == ["ALPHA-1"]
    options = client.get(
        reverse("jira_integration:api_backlog_filters"), {"project_key": "ALPHA"}
    ).json()
    assert options["types"] == ["Task"]
    assert [
        link.to_key
        for link in get_issue(people["anna"].user, source.issue_key).visible_links
    ] == ["BETA-1"]
    client.force_login(people["masha"].user)
    for route in ("issue", "api_issue"):
        assert (
            client.get(
                reverse(f"jira_integration:{route}", args=[source.issue_key])
            ).status_code
            == 404
        )


def test_board_uses_each_boards_order_not_global_position(world):
    people, projects, configs, issue = world
    done = JiraStatus.objects.create(
        jira_id="done", name="Done", category="done", position=-99
    )
    todo = JiraStatus.objects.get(jira_id="todo")
    for key, order in [("ALPHA", [done, todo]), ("BETA", [todo, done])]:
        sprint = JiraSprint.objects.create(
            jira_id=key, project=projects[key], name=key, state="active"
        )
        one = issue(f"{key}-1", sprint=sprint)
        two = issue(f"{key}-2", sprint=sprint)
        two.status = done
        two.save()
        for n, status in enumerate(order):
            BoardStatusOrder.objects.create(
                connection=configs[key], status=status, position=n
            )
        columns = get_board(people["anna"].user, key)["columns"]
        assert [c["status"] for c in columns] == [status.name for status in order]
        assert sum(len(c["issues"]) for c in columns) == 2
        assert one.project_id == projects[key].pk


def test_status_and_retry_progress_are_independent(world, client):
    people, _, configs, _ = world
    now = timezone.now()
    for key in ("ALPHA", "BETA", "GAMMA"):
        run = JiraSyncRun.objects.create(
            connection=configs[key],
            source="rest",
            mode="full",
            status="success" if key == "ALPHA" else "failed",
            finished_at=now,
        )
        ProjectSyncCursor.objects.create(
            connection=configs[key], run=run, retry_count=3 if key == "GAMMA" else 0
        )
    JiraSyncRun.objects.create(
        source="rest",
        mode="full",
        status="failed",
        started_at=now + timedelta(seconds=10),
    )
    client.force_login(people["anna"].user)
    response = client.get(
        reverse("jira_integration:api_status"), {"project_key": "ALPHA"}
    )
    assert response.json()["status"] == "success"
    assert ProjectSyncCursor.objects.get(connection=configs["ALPHA"]).retry_count == 0
    assert ProjectSyncCursor.objects.get(connection=configs["GAMMA"]).retry_count == 3


def test_binding_change_revokes_before_failed_then_successful_storage(
    world, client, django_user_model
):
    people, _, configs, issue = world
    binding = AudienceOptionBinding.objects.create(
        connection=configs["ALPHA"], option_id="person", module_user=people["anna"]
    )
    obj = issue(mode="selected", options=["person"], recipients=("anna",))
    staff = django_user_model.objects.create_superuser(
        username="admin", password="test-only"
    )
    client.force_login(staff)
    url = reverse(
        "admin:jira_integration_audienceoptionbinding_change", args=[binding.pk]
    )
    response = client.post(url, {"module_user": people["ilya"].pk, "_save": "Save"})
    assert response.status_code == 302
    binding.refresh_from_db()
    assert binding.module_user == people["ilya"]
    assert not visible_issues_for(people["anna"].user).exists()
    assert not visible_issues_for(people["ilya"].user).exists()
    request = AudienceReprocessRequest.objects.get(issue=obj)
    assert request.reason == "audience_binding_changed"
    obj.refresh_from_db()
    assert request.access_version == obj.access_version == 1

    # Simulate the worker's separate card+recipient transaction, NOT its parser.
    with pytest.raises(RuntimeError), transaction.atomic():
        JiraIssue.objects.filter(pk=obj.pk).update(
            publication_allowed=True, visibility_mode="selected"
        )
        JiraIssueRecipient.objects.create(issue=obj, module_user=people["ilya"])
        raise RuntimeError("card save failed")
    assert not visible_issues_for(people["anna"].user).exists()
    assert not visible_issues_for(people["ilya"].user).exists()
    assert AudienceReprocessRequest.objects.filter(issue=obj).exists()
    with transaction.atomic():
        ProjectSyncConfig.objects.select_for_update().get(pk=configs["ALPHA"].pk)
        JiraIssue.objects.filter(pk=obj.pk).update(
            publication_allowed=True, visibility_mode="selected", audience_error=""
        )
        JiraIssueRecipient.objects.create(issue=obj, module_user=people["ilya"])
        AudienceReprocessRequest.objects.filter(
            pk=request.pk, access_version=request.access_version
        ).delete()
    assert get_issue(people["ilya"].user, obj.issue_key) == obj
    assert not visible_issues_for(people["anna"].user).exists()


def test_repeated_invalidation_cannot_acknowledge_newer_request(world):
    _, _, configs, issue = world
    obj = issue()
    revoke_audience(configs["ALPHA"], [obj.pk], reason="audience_changed")
    old = AudienceReprocessRequest.objects.get(issue=obj)
    revoke_audience(configs["ALPHA"], [obj.pk], reason="audience_changed")
    AudienceReprocessRequest.objects.filter(
        pk=old.pk, access_version=old.access_version
    ).delete()
    assert (
        AudienceReprocessRequest.objects.get(issue=obj).access_version
        == old.access_version + 1
    )


@pytest.mark.parametrize(
    "action", ["delete", "bulk_delete", "profile_delete", "create_unknown"]
)
def test_binding_deletion_and_unknown_option_repair_queue_affected_tasks(world, action):
    people, _, configs, issue = world
    if action != "create_unknown":
        binding = AudienceOptionBinding.objects.create(
            connection=configs["ALPHA"], option_id="person", module_user=people["anna"]
        )
    obj = issue(mode="selected", options=["person"], recipients=("anna",))
    untouched = issue("ALPHA-2")
    if action == "delete":
        binding.delete()
    elif action == "bulk_delete":
        AudienceOptionBinding.objects.filter(pk=binding.pk).delete()
    elif action == "profile_delete":
        people["anna"].delete()
    else:
        obj.publication_allowed = False
        obj.visibility_mode = "closed"
        obj.save()
        AudienceOptionBinding.objects.create(
            connection=configs["ALPHA"], option_id="person", module_user=people["ilya"]
        )
    obj.refresh_from_db()
    untouched.refresh_from_db()
    assert not obj.publication_allowed
    assert not obj.recipients.exists()
    assert untouched.publication_allowed
    assert AudienceReprocessRequest.objects.filter(issue=obj).exists()


def test_configuration_change_closes_old_audience(world):
    people, _, configs, issue = world
    obj = issue()
    config = configs["ALPHA"]
    config.team_option_id = "new-team"
    config.save()
    assert not visible_issues_for(people["anna"].user).exists()
    assert AudienceReprocessRequest.objects.filter(issue=obj).exists()
    config.refresh_from_db()
    assert config.audience_revision == 1


def test_model_constraints_and_admin_guardrails(world):
    people, projects, configs, issue = world
    with pytest.raises(ValidationError):
        AudienceOptionBinding.objects.create(
            connection=configs["ALPHA"], option_id="team", module_user=people["anna"]
        )
    with pytest.raises(IntegrityError), transaction.atomic():
        ProjectMembership.objects.create(
            project=projects["ALPHA"], module_user=people["anna"]
        )
    obj = issue(mode="selected", recipients=("anna",))
    with pytest.raises(IntegrityError), transaction.atomic():
        JiraIssueRecipient.objects.create(issue=obj, module_user=people["anna"])
    JiraSprint.objects.create(
        project=projects["ALPHA"], jira_id="one", name="one", state="active"
    )
    with pytest.raises(IntegrityError), transaction.atomic():
        JiraSprint.objects.create(
            project=projects["ALPHA"], jira_id="two", name="two", state="active"
        )
    assert "publication_allowed" in admin.site._registry[JiraIssue].readonly_fields
    assert not admin.site._registry[AudienceReprocessRequest].has_delete_permission(
        None
    )


def test_private_audience_field_not_exposed_even_if_marked_for_display(world, client):
    people, _, _, issue = world
    issue(custom_fields={"customfield_100": ["person"]})
    JiraFieldDef.objects.create(
        jira_field_id="customfield_100",
        name="Audience",
        value_type="array",
        purpose="display",
        is_enabled=True,
    )
    client.force_login(people["anna"].user)
    data = client.get(reverse("jira_integration:api_issue", args=["ALPHA-1"])).json()
    assert data["custom_fields"] == {}
    assert (
        not {"recipients", "audience_option_ids", "publication_allowed", "owner_ref"}
        & data.keys()
    )


@pytest.mark.parametrize("page", ["board", "backlog"])
def test_html_project_selection_and_foreign_project(world, client, page):
    people, _, _, _ = world
    client.force_login(people["anna"].user)
    url = reverse(f"jira_integration:{page}")
    assert client.get(url).context["project_selection_required"]
    response = client.get(url, {"project_key": "ALPHA"})
    assert response.status_code == 200
    assert "?project_key=ALPHA" in response.content.decode()
    assert client.get(url, {"project_key": "GAMMA"}).status_code == 404


@pytest.mark.parametrize("bulk", [False, True])
def test_deleting_connection_with_bindings_and_pending_requests_closes_access(
    world, bulk
):
    people, projects, configs, issue = world
    config = configs["ALPHA"]
    AudienceOptionBinding.objects.create(
        connection=config, option_id="person", module_user=people["anna"]
    )
    obj = issue(mode="selected", options=["person"], recipients=("anna",))
    if bulk:
        ProjectSyncConfig.objects.filter(pk=config.pk).delete()
    else:
        config.delete()
    ProjectSyncConfig.objects.create(
        project=projects["ALPHA"],
        board_id=99,
        audience_field_id="customfield_100",
        team_option_id="team",
    )
    obj.refresh_from_db()
    assert not obj.publication_allowed
    assert not obj.recipients.exists()
    assert not AudienceReprocessRequest.objects.filter(issue=obj).exists()


@pytest.mark.parametrize(
    "error", ["empty_audience", "unknown_option", "mixed_audience"]
)
def test_audience_error_blocks_even_inconsistent_open_mode(world, error):
    people, _, _, issue = world
    issue(mode="team", published=True, audience_error=error)
    assert not visible_issues_for(people["anna"].user).exists()


@pytest.mark.parametrize("route", ["api_projects", "api_backlog_filters"])
@pytest.mark.parametrize(
    "actor,expected", [("anonymous", 401), ("staff", 403), ("inactive", 403)]
)
def test_new_endpoints_keep_role_guards(world, client, route, actor, expected):
    people, _, _, _ = world
    person = people["anna"]
    if actor != "anonymous":
        if actor == "staff":
            person.role = "staff"
        else:
            person.is_active = False
        person.save()
        client.force_login(person.user)
    assert client.get(reverse(f"jira_integration:{route}")).status_code == expected


@pytest.mark.parametrize("route", ["api_projects", "api_backlog_filters"])
def test_new_endpoints_reject_writes_and_unknown_params(world, client, route):
    people, _, _, _ = world
    client.force_login(people["ilya"].user)
    url = reverse(f"jira_integration:{route}")
    response = client.post(url)
    assert response.status_code == 405
    assert response["Allow"] == "GET"
    assert client.get(url, {"unknown": "x"}).status_code == 400
