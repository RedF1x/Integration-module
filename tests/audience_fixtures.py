"""Explicit audience fixtures for existing web regression tests."""

from jira_integration.models import ProjectMembership, ProjectSyncConfig


def connect_member(project, profile):
    config, _ = ProjectSyncConfig.objects.get_or_create(
        project=project,
        defaults={
            "board_id": project.pk,
            "audience_field_id": "customfield_test",
            "team_option_id": "team",
        },
    )
    ProjectMembership.objects.get_or_create(project=project, module_user=profile)
    return config


def publish_for(issue, profile):
    config = connect_member(issue.project, profile)
    issue.publication_allowed = True
    issue.visibility_mode = "selected"
    issue.audience_field_id = config.audience_field_id
    issue.audience_option_ids = ["test-option"]
    issue.save()
    issue.recipients.add(profile)
    return issue
