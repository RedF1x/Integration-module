import pytest
from django.utils import timezone

from jira_integration.models import (
    JiraIssue,
    JiraIssueRecipient,
    JiraProject,
    JiraStatus,
    ModuleUser,
    ProjectMembership,
    ProjectSyncConfig,
)


@pytest.fixture
def world(django_user_model):
    people = {}
    for name in ("anna", "ilya", "masha"):
        people[name] = ModuleUser.objects.create(
            user=django_user_model.objects.create_user(username=name),
            role="intern",
            is_active=True,
        )
    projects, configs = {}, {}
    for number, key in enumerate(("ALPHA", "BETA", "GAMMA", "EMPTY"), 1):
        projects[key] = JiraProject.objects.create(
            jira_id=str(number),
            project_key=key,
            name=key,
            is_enabled=True,
        )
        configs[key] = ProjectSyncConfig.objects.create(
            project=projects[key],
            board_id=number,
            audience_field_id="customfield_100",
            team_option_id="team",
        )
    for name, keys in {
        "anna": ("ALPHA", "BETA", "EMPTY"),
        "ilya": ("ALPHA",),
        "masha": ("BETA",),
    }.items():
        for key in keys:
            ProjectMembership.objects.create(
                project=projects[key], module_user=people[name]
            )
    status = JiraStatus.objects.create(jira_id="todo", name="To do", category="todo")

    def issue(
        key="ALPHA-1",
        *,
        mode="team",
        published=True,
        options=None,
        recipients=(),
        **kwargs,
    ):
        now = timezone.now()
        obj = JiraIssue.objects.create(
            jira_id=key,
            issue_key=key,
            project=projects[key.split("-")[0]],
            status=status,
            summary=key,
            issue_type="Task",
            updated_jira=now,
            synced_at=now,
            visibility_mode=mode,
            publication_allowed=published,
            audience_field_id="customfield_100",
            audience_option_ids=options if options is not None else ["team"],
            **kwargs,
        )
        for person in recipients:
            JiraIssueRecipient.objects.create(issue=obj, module_user=people[person])
        return obj

    return people, projects, configs, issue
