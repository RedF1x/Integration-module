from django.core.paginator import Paginator
from django.db.models import Case, Exists, F, Max, OuterRef, Prefetch, Q, Subquery, When
from django.shortcuts import get_object_or_404

from .identity import get_identity_provider
from .models import (
    BoardStatusOrder,
    JiraIssue,
    JiraIssueLink,
    JiraIssueRecipient,
    JiraProject,
    JiraSprint,
    JiraStatus,
    ModuleUser,
)


class ProjectSelectionRequired(ValueError):
    pass


def available_projects_for(user):
    profile = get_identity_provider().get_profile(user)
    if profile is None or profile.role != ModuleUser.Role.INTERN:
        return JiraProject.objects.none()
    return JiraProject.objects.filter(
        is_enabled=True,
        sync_config__isnull=False,
        memberships__module_user=profile,
    ).order_by("project_key")


def select_project(user, project_key=None):
    projects = available_projects_for(user)
    if project_key is not None:
        return get_object_or_404(projects, project_key=project_key)
    choices = list(projects[:2])
    if len(choices) > 1:
        raise ProjectSelectionRequired("Выберите проект.")
    return choices[0] if choices else None


def visible_issues_for(user):
    profile = get_identity_provider().get_profile(user)
    if profile is None or profile.role != ModuleUser.Role.INTERN:
        return JiraIssue.objects.none()
    recipients = JiraIssueRecipient.objects.filter(
        issue_id=OuterRef("pk"),
        module_user=profile,
    )
    return (
        JiraIssue.objects.filter(
            project__is_enabled=True,
            project__sync_config__isnull=False,
            project__memberships__module_user=profile,
            publication_allowed=True,
            audience_error="",
            audience_field_id=F("project__sync_config__audience_field_id"),
        )
        .alias(is_recipient=Exists(recipients))
        .filter(
            Q(visibility_mode=JiraIssue.Visibility.TEAM)
            | Q(visibility_mode=JiraIssue.Visibility.SELECTED, is_recipient=True),
        )
    )


def _project_issues(user, project_key=None):
    project = select_project(user, project_key)
    if project is None:
        return JiraIssue.objects.none()
    return visible_issues_for(user).filter(project=project)


def get_issue(user, key):
    visible = visible_issues_for(user)
    visible_links = JiraIssueLink.objects.filter(
        to_key__in=visible.values("issue_key"),
    ).order_by("pk")

    issues = visible.select_related(
        "project", "status", "sprint", "assignee"
    ).prefetch_related(
        Prefetch("links", queryset=visible_links, to_attr="visible_links"),
    )
    return get_object_or_404(issues, issue_key=key)


def get_board(user, project_key=None):
    visible = _project_issues(user, project_key).filter(
        sprint__state=JiraSprint.State.ACTIVE,
        sprint__project_id=F("project_id"),
    )

    sprint = (
        JiraSprint.objects.filter(pk__in=visible.values("sprint_id"))
        .order_by(F("start_date").desc(nulls_last=True), "jira_id")
        .first()
    )
    if sprint is None:
        return {"sprint": None, "columns": [], "synced_at": None}

    category_order = Case(
        When(status__category=JiraStatus.Category.TODO, then=0),
        When(status__category=JiraStatus.Category.IN_PROGRESS, then=1),
        When(status__category=JiraStatus.Category.DONE, then=2),
        default=3,
    )
    positions = BoardStatusOrder.objects.filter(
        connection__project_id=OuterRef("project_id"),
        status_id=OuterRef("status_id"),
    ).values("position")[:1]
    issues = (
        visible.filter(sprint=sprint)
        .alias(board_position=Subquery(positions))
        .select_related("status", "assignee")
        .order_by(
            F("board_position").asc(nulls_last=True),
            category_order,
            "status_id",
            F("rank").asc(nulls_last=True),
            "issue_key",
        )
    )

    columns = {}
    synced_at = None
    for issue in issues:
        if issue.status_id not in columns:
            columns[issue.status_id] = {
                "status": issue.status.name,
                "category": issue.status.category,
                "issues": [],
            }
        columns[issue.status_id]["issues"].append(issue)
        if synced_at is None or issue.synced_at > synced_at:
            synced_at = issue.synced_at

    return {"sprint": sprint, "columns": list(columns.values()), "synced_at": synced_at}


def get_backlog(
    user, filters=None, sort="rank", page=1, *, page_size=20, project_key=None
):
    issues = _backlog_issues_for(user, project_key)

    filter_fields = {
        "assignee": "assignee__account_id",
        "status": "status__jira_id",
        "type": "issue_type",
    }
    for name, value in (filters or {}).items():
        if name not in filter_fields:
            raise ValueError(f"Неизвестный фильтр: {name}")
        if value is not None and value != "":
            issues = issues.filter(**{filter_fields[name]: value})

    sort_fields = {
        "rank": (F("rank").asc(nulls_last=True), "issue_key"),
        "updated": ("-updated_jira", "issue_key"),
        "key": ("issue_key",),
        "priority": (F("priority_order").asc(nulls_last=True), "issue_key"),
    }
    if sort not in sort_fields:
        raise ValueError(f"Неизвестная сортировка: {sort}")
    if not 1 <= page_size <= 100:
        raise ValueError("Размер страницы должен быть от 1 до 100.")

    ordered = issues.select_related("status", "assignee").order_by(*sort_fields[sort])
    paginator = Paginator(ordered, page_size)
    current_page = paginator.page(page)

    return {
        "count": paginator.count,
        "results": list(current_page.object_list),
        "synced_at": issues.aggregate(latest=Max("synced_at"))["latest"],
    }


def _backlog_issues_for(user, project_key=None):
    return _project_issues(user, project_key).exclude(
        sprint__state=JiraSprint.State.ACTIVE
    )


def get_backlog_filter_options(user, project_key=None):
    issues = _backlog_issues_for(user, project_key)

    return {
        "statuses": list(
            issues.order_by("status__name", "status__jira_id")
            .values_list("status__jira_id", "status__name")
            .distinct()
        ),
        "types": list(
            issues.order_by("issue_type")
            .values_list("issue_type", flat=True)
            .distinct()
        ),
        "assignees": list(
            issues.filter(assignee__isnull=False)
            .order_by("assignee__display_name", "assignee__account_id")
            .values_list("assignee__account_id", "assignee__display_name")
            .distinct()
        ),
    }
