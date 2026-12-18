from django.contrib import admin
from django.urls import path

from .models import (
    AudienceOptionBinding,
    AudienceReprocessRequest,
    BoardStatusOrder,
    JiraComment,
    JiraFieldDef,
    JiraIssue,
    JiraIssueLink,
    JiraProject,
    JiraSprint,
    JiraStatus,
    JiraSyncRun,
    JiraUser,
    JiraVisibilityRule,
    ModuleUser,
    ProjectMembership,
    ProjectSyncConfig,
)
from .project_wizard import connect_project


@admin.register(JiraIssue)
class JiraIssueAdmin(admin.ModelAdmin):
    list_display = ("issue_key", "summary", "project", "status", "assignee")
    readonly_fields = (
        "project",
        "publication_allowed",
        "visibility_mode",
        "audience_field_id",
        "audience_option_ids",
        "audience_error",
        "access_version",
    )
    search_fields = ("issue_key", "summary")
    list_filter = ("project", "status")
    list_select_related = ("project", "status", "assignee")

    def has_add_permission(self, request):
        return False


@admin.register(JiraSyncRun)
class JiraSyncRunAdmin(admin.ModelAdmin):
    list_display = (
        "started_at",
        "connection",
        "source",
        "mode",
        "status",
        "failed_count",
    )
    list_filter = ("connection", "status", "mode")
    ordering = ("-started_at",)


admin.site.register(
    [
        JiraComment,
        JiraFieldDef,
        JiraIssueLink,
        JiraSprint,
        JiraStatus,
        JiraUser,
        JiraVisibilityRule,
        ModuleUser,
    ]
)


class MembershipInline(admin.TabularInline):
    model = ProjectMembership
    extra = 0


@admin.register(JiraProject)
class JiraProjectAdmin(admin.ModelAdmin):
    list_display = ("project_key", "name", "is_enabled")
    search_fields = ("project_key", "name")
    inlines = [MembershipInline]
    change_list_template = "jira_integration/admin/project_list.html"

    def get_urls(self):
        return [
            path(
                "connect/",
                self.admin_site.admin_view(connect_project),
                name="jira_connect",
            ),
            path(
                "connect/<uuid:lookup_id>/",
                self.admin_site.admin_view(connect_project),
                name="jira_connect_result",
            ),
        ] + super().get_urls()


@admin.register(ProjectMembership)
class ProjectMembershipAdmin(admin.ModelAdmin):
    list_display = ("project", "module_user")
    list_filter = ("project",)
    list_select_related = ("project", "module_user__user")
    search_fields = ("module_user__user__username", "project__project_key")


class BoardStatusInline(admin.TabularInline):
    model = BoardStatusOrder
    extra = 0


@admin.register(ProjectSyncConfig)
class ProjectSyncConfigAdmin(admin.ModelAdmin):
    list_display = ("project", "board_id", "audience_field_id", "team_option_id")
    inlines = [BoardStatusInline]
    readonly_fields = ("audience_revision",)

    def get_readonly_fields(self, request, obj=None):
        return self.readonly_fields + (("project",) if obj else ())


@admin.register(AudienceOptionBinding)
class AudienceOptionBindingAdmin(admin.ModelAdmin):
    list_display = ("connection", "option_id", "module_user")
    list_filter = ("connection",)
    list_select_related = ("connection__project", "module_user__user")

    def get_readonly_fields(self, request, obj=None):
        return ("connection", "option_id") if obj else ()


@admin.register(AudienceReprocessRequest)
class AudienceReprocessRequestAdmin(admin.ModelAdmin):
    list_display = ("issue", "connection", "reason", "attempts", "next_attempt_at")
    list_filter = ("connection", "reason")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
