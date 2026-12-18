from django.contrib.auth import views as auth_views
from django.urls import path

from . import api, views
from .forms import JiraAuthenticationForm

app_name = "jira_integration"

urlpatterns = [
    path("", views.index, name="index"),
    path("board/", views.board, name="board"),
    path("backlog/", views.backlog, name="backlog"),
    path("issues/<str:key>/", views.issue_detail, name="issue"),
    path(
        "login/",
        auth_views.LoginView.as_view(
            template_name="jira_integration/login.html",
            authentication_form=JiraAuthenticationForm,
            redirect_authenticated_user=True,
            next_page="jira_integration:board",
        ),
        name="login",
    ),
    path("logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("api/projects/", api.projects, name="api_projects"),
    path("api/backlog/filters/", api.backlog_filters, name="api_backlog_filters"),
    path("api/backlog/", api.backlog, name="api_backlog"),
    path("api/board/", api.board, name="api_board"),
    path("api/status/", api.sync_status, name="api_status"),
    path("api/issues/<str:key>/", api.issue_detail, name="api_issue"),
]
