from django.shortcuts import render

from .decorators import intern_required
from .selectors import (
    ProjectSelectionRequired,
    available_projects_for,
    get_backlog_filter_options,
    get_issue,
    select_project,
)


def project_context(request):
    context = {"available_projects": available_projects_for(request.user)}
    try:
        context["selected_project"] = select_project(
            request.user,
            request.GET.get("project_key"),
        )
        context["project_selection_required"] = False
    except ProjectSelectionRequired:
        context["selected_project"] = None
        context["project_selection_required"] = True
    return context


@intern_required
def index(request):
    return render(request, "jira_integration/index.html")


@intern_required
def board(request):
    return render(request, "jira_integration/board.html", project_context(request))


@intern_required
def backlog(request):
    context = project_context(request)
    project = context["selected_project"]
    context["filter_options"] = (
        get_backlog_filter_options(request.user, project.project_key)
        if project
        else {"statuses": [], "types": [], "assignees": []}
    )
    return render(request, "jira_integration/backlog.html", context)


@intern_required
def issue_detail(request, key):
    issue = get_issue(request.user, key)
    return render(
        request,
        "jira_integration/issue.html",
        {"issue_key": issue.issue_key, "selected_project": issue.project},
    )
