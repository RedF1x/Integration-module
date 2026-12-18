from datetime import timedelta
from unittest.mock import patch

import pytest
from django.urls import reverse
from django.utils import timezone

from jira_integration.models import JiraProject, ModuleUser, ProjectSyncConfig
from jira_integration.queueing.models import ProjectLookup
from jira_integration.sources.project_lookup import LookupProblem, find_fields

pytestmark = pytest.mark.django_db


@pytest.fixture
def result():
    return {
        "name": "Delta",
        "id": "400",
        "boards": [{"id": "11", "name": "Board"}],
        "fields": {
            "customfield_10": {
                "team": "201",
                "options": {
                    "201": "Вся команда проекта",
                    "202": "Первый",
                    "203": "Другой",
                },
                "types": ["Задача"],
            }
        },
    }


@pytest.fixture
def preview(admin_user, result):
    item = ProjectLookup.objects.create(owner=admin_user, key="DELTA", result=result)
    return reverse("admin:jira_connect_result", args=[item.pk])


def test_lookup_key(admin_client):
    url = reverse("admin:jira_connect")
    with patch("jira_integration.project_wizard.enqueue_lookup") as enqueue:
        assert admin_client.post(url, {"key": "../secret"}).status_code == 200
        enqueue.assert_not_called()
        response = admin_client.post(url, {"key": " delta "})
        item = ProjectLookup.objects.get()
        assert item.key == "DELTA"
        enqueue.assert_called_once_with(item)
        assert not JiraProject.objects.exists()
        assert "refresh" in admin_client.get(response.url).content.decode()
        assert (
            "Подключить из Jira"
            in admin_client.get(
                reverse("admin:jira_integration_jiraproject_changelist")
            ).content.decode()
        )


def test_denied_to_staff(client, django_user_model, preview):
    client.force_login(
        django_user_model.objects.create_user(username="staff", is_staff=True)
    )
    assert client.get(reverse("admin:jira_connect")).status_code == 403
    assert client.post(preview, {"board": "11"}).status_code == 403
    client.force_login(django_user_model.objects.create_superuser(username="other"))
    assert client.get(preview).status_code == 404


def test_connect(admin_client, preview, world):
    people = world[0]
    anna = people["anna"].pk
    ilya = people["ilya"].pk
    body = admin_client.get(preview).content.decode()
    assert "Первый" in body and "Board" in body
    response = admin_client.post(
        preview,
        {
            "board": "11",
            "person_202": anna,
            "members": [ilya],
            "team": "202",
            "person_201": ilya,
        },
    )
    assert response.status_code == 302
    cfg = ProjectSyncConfig.objects.get(board_id=11)
    assert cfg.project.is_enabled and cfg.project.jira_id == "400"
    assert (cfg.team_option_id, cfg.audience_field_id) == ("201", "customfield_10")
    assert set(cfg.project.memberships.values_list("module_user_id", flat=True)) == {
        anna,
        ilya,
    }
    assert list(cfg.option_bindings.values_list("option_id", "module_user_id")) == [
        ("202", anna)
    ]
    assert admin_client.post(preview, {"board": "11"}).status_code == 404


def test_reject_invalid_values(admin_client, preview, world):
    anna = world[0]["anna"]
    for data in [
        {"board": "12"},
        {"board": "11", "person_202": anna.pk, "person_203": anna.pk},
    ]:
        assert admin_client.post(preview, data).context["form"].errors
    ModuleUser.objects.filter(pk=anna.pk).update(is_active=False)
    assert (
        admin_client.post(preview, {"board": "11", "members": [anna.pk]})
        .context["form"]
        .errors
    )
    assert not JiraProject.objects.filter(project_key="DELTA").exists()


def test_ambiguous_and_expired(admin_client, preview, result):
    result["fields"]["customfield_20"] = result["fields"]["customfield_10"]
    result["boards"].append({"id": "12", "name": "Board 2"})
    ProjectLookup.objects.update(result=result)
    assert (
        "несколько полей"
        in admin_client.post(preview, {"board": "11"}).content.decode()
    )
    assert (
        admin_client.post(preview + "?field=customfield_20", {}).context["form"].errors
    )
    ProjectLookup.objects.update(created=timezone.now() - timedelta(minutes=16))
    assert (
        "устарели"
        in admin_client.post(
            preview + "?field=customfield_20", {"board": "11"}
        ).content.decode()
    )
    assert not JiraProject.objects.exists()


def test_rollback_on_board_collision(admin_client, preview, world, result):
    result["boards"][0]["id"] = "1"
    ProjectLookup.objects.update(result=result)
    assert admin_client.post(preview, {"board": "1"}).context["form"].errors
    assert not JiraProject.objects.filter(project_key="DELTA").exists()


def test_existing_untouched(admin_client, preview):
    project = JiraProject.objects.create(project_key="DELTA", jira_id="400", name="old")
    assert "уже есть" in admin_client.post(preview, {"board": "11"}).content.decode()
    project.refresh_from_db()
    assert project.name == "old" and not project.is_enabled
    assert not ProjectSyncConfig.objects.exists()


def test_options_require_explicit_team():
    class Client:
        def request(self, method, path, params):
            if path.endswith("issuetypes"):
                return {
                    "issueTypes": [{"id": "5", "name": "Story"}],
                    "startAt": 0,
                    "total": 1,
                }
            return {
                "fields": [
                    {
                        "fieldId": "customfield_12",
                        "name": "Кому показать",
                        "schema": {"type": "array", "items": "option"},
                        "allowedValues": [{"id": "1", "value": "Вася"}],
                    }
                ],
                "startAt": 0,
                "total": 1,
            }

    with pytest.raises(LookupProblem, match="Вся команда проекта"):
        find_fields(Client(), "DELTA")
