from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone


class JiraProject(models.Model):
    jira_id = models.TextField(unique=True)
    project_key = models.TextField(unique=True)
    name = models.TextField()
    is_enabled = models.BooleanField(default=False)

    class Meta:
        db_table = "jira_project"

    def __str__(self):
        return self.project_key


class JiraStatus(models.Model):
    class Category(models.TextChoices):
        TODO = "todo", "К выполнению"
        IN_PROGRESS = "in_progress", "В работе"
        DONE = "done", "Готово"

    jira_id = models.TextField(unique=True)
    name = models.TextField()
    category = models.CharField(max_length=11, choices=Category.choices)
    position = models.IntegerField(default=0)

    class Meta:
        db_table = "jira_status"

    def __str__(self):
        return self.name


class JiraUser(models.Model):
    account_id = models.TextField(unique=True)
    display_name = models.TextField()
    email = models.EmailField(blank=True, null=True)
    avatar_url = models.TextField(blank=True, null=True)

    class Meta:
        db_table = "jira_user"

    def __str__(self):
        return self.display_name


class JiraSprint(models.Model):
    class State(models.TextChoices):
        FUTURE = "future", "Запланирован"
        ACTIVE = "active", "Активен"
        CLOSED = "closed", "Завершён"

    jira_id = models.TextField(unique=True)
    project = models.ForeignKey(
        JiraProject,
        on_delete=models.PROTECT,
        related_name="sprints",
    )
    name = models.TextField()
    state = models.CharField(max_length=6, choices=State.choices)
    start_date = models.DateTimeField(null=True, blank=True)
    end_date = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "jira_sprint"
        constraints = [
            models.UniqueConstraint(
                fields=["project"],
                condition=models.Q(state="active"),
                name="jira_one_active_sprint_per_project",
            ),
        ]

    def __str__(self):
        return self.name


class JiraIssue(models.Model):
    class Visibility(models.TextChoices):
        CLOSED = "closed", "Закрыта"
        TEAM = "team", "Вся команда проекта"
        SELECTED = "selected", "Выбранные практиканты"

    publication_allowed = models.BooleanField(default=False)
    visibility_mode = models.CharField(
        max_length=8,
        choices=Visibility.choices,
        default=Visibility.CLOSED,
    )
    # Preserve the last raw audience even when closed, for binding invalidation.
    audience_field_id = models.CharField(max_length=128, blank=True, default="")
    audience_option_ids = models.JSONField(default=list, blank=True)
    audience_error = models.CharField(max_length=64, blank=True, default="")
    access_version = models.PositiveBigIntegerField(default=0)
    recipients = models.ManyToManyField(
        "ModuleUser",
        through="JiraIssueRecipient",
        related_name="received_issues",
    )

    jira_id = models.TextField(unique=True)
    issue_key = models.TextField(unique=True)
    project = models.ForeignKey(
        JiraProject,
        on_delete=models.PROTECT,
        related_name="issues",
    )
    sprint = models.ForeignKey(
        JiraSprint,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="issues",
    )
    status = models.ForeignKey(
        JiraStatus,
        on_delete=models.PROTECT,
        related_name="issues",
    )
    assignee = models.ForeignKey(
        JiraUser,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="assigned_issues",
    )
    owner_ref = models.TextField(null=True, blank=True, db_index=True)

    summary = models.TextField()
    issue_type = models.TextField()
    priority = models.TextField(null=True, blank=True)
    priority_order = models.IntegerField(null=True, blank=True)
    description_html = models.TextField(null=True, blank=True)
    labels = models.JSONField(default=list, blank=True)
    custom_fields = models.JSONField(default=dict, blank=True)
    rank = models.TextField(null=True, blank=True)

    updated_jira = models.DateTimeField(db_index=True)
    synced_at = models.DateTimeField()

    class Meta:
        db_table = "jira_issue"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(visibility_mode__in=["closed", "team", "selected"]),
                name="jira_issue_visibility_valid",
            ),
        ]
        indexes = [
            models.Index(
                fields=["sprint", "status"], name="jira_issue_sprint_status_idx"
            ),
        ]

    def __str__(self):
        return self.issue_key


class JiraComment(models.Model):
    jira_id = models.TextField(unique=True)
    issue = models.ForeignKey(
        JiraIssue,
        on_delete=models.CASCADE,
        related_name="comments",
    )
    author = models.ForeignKey(
        JiraUser,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="comments",
    )
    body_html = models.TextField()
    created_jira = models.DateTimeField()

    class Meta:
        db_table = "jira_comment"


class JiraIssueLink(models.Model):
    class Direction(models.TextChoices):
        INWARD = "inward", "Входящая"
        OUTWARD = "outward", "Исходящая"

    from_issue = models.ForeignKey(
        JiraIssue,
        on_delete=models.CASCADE,
        related_name="links",
    )
    to_key = models.TextField()
    link_type = models.TextField()
    direction = models.CharField(max_length=7, choices=Direction.choices)

    class Meta:
        db_table = "jira_issue_link"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(direction__in=["inward", "outward"]),
                name="jira_link_direction_valid",
            ),
            models.UniqueConstraint(
                fields=["from_issue", "to_key", "link_type", "direction"],
                name="jira_link_unique_relation",
            ),
        ]


class JiraFieldDef(models.Model):
    class Purpose(models.TextChoices):
        DISPLAY = "display", "Показывать практиканту"
        INTERN_DESCRIPTION = "intern_description", "Описание для практиканта"
        POLICY_FLAG = "policy_flag", "Проверка видимости"
        OWNER = "owner", "Определение владельца"

    jira_field_id = models.TextField(unique=True)
    name = models.TextField()
    value_type = models.TextField()
    purpose = models.CharField(max_length=18, choices=Purpose.choices)
    is_enabled = models.BooleanField(default=False)

    class Meta:
        db_table = "jira_field_def"

    def __str__(self):
        return f"{self.name} ({self.jira_field_id})"


class JiraVisibilityRule(models.Model):
    class Source(models.TextChoices):
        LABEL = "label", "Метка Jira"
        CUSTOM_FIELD = "custom_field", "Кастомное поле Jira"

    project = models.ForeignKey(
        JiraProject,
        on_delete=models.CASCADE,
        related_name="visibility_rules",
    )
    source = models.CharField(max_length=12, choices=Source.choices)
    field_def = models.ForeignKey(
        JiraFieldDef,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="visibility_rules",
    )
    expected_value = models.JSONField()
    is_enabled = models.BooleanField(default=False)

    class Meta:
        db_table = "jira_visibility_rule"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(source__in=["label", "custom_field"]),
                name="jira_rule_source_valid",
            ),
        ]


class ModuleUser(models.Model):
    class Role(models.TextChoices):
        INTERN = "intern", "Практикант"
        STAFF = "staff", "Сотрудник"

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="jira_module_profile",
    )
    jira_user = models.OneToOneField(
        JiraUser,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="module_profile",
    )
    role = models.CharField(max_length=6, choices=Role.choices)
    owner_ref = models.TextField(null=True, blank=True)
    is_active = models.BooleanField(default=False)

    class Meta:
        db_table = "jira_module_user"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(role__in=["intern", "staff"]),
                name="jira_module_user_role_valid",
            ),
        ]

    def __str__(self):
        return self.user.username


class JiraSyncRun(models.Model):
    class Status(models.TextChoices):
        RUNNING = "running", "Выполняется"
        SUCCESS = "success", "Завершён успешно"
        FAILED = "failed", "Завершён с ошибкой"

    class Source(models.TextChoices):
        MOCK = "mock", "Файловый источник"
        REST = "rest", "Jira REST API"

    class Mode(models.TextChoices):
        FULL = "full", "Полная загрузка"
        INCREMENTAL = "incremental", "Загрузка изменений"

    connection = models.ForeignKey(
        "ProjectSyncConfig",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="sync_runs",
        help_text="Пусто только у запусков старого загрузчика.",
    )
    started_at = models.DateTimeField(default=timezone.now)
    finished_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(
        max_length=7,
        choices=Status.choices,
        default=Status.RUNNING,
    )
    source = models.CharField(max_length=4, choices=Source.choices)
    mode = models.CharField(max_length=11, choices=Mode.choices)
    requested_by = models.ForeignKey(
        ModuleUser,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="requested_sync_runs",
    )
    created_count = models.IntegerField(default=0)
    updated_count = models.IntegerField(default=0)
    deleted_count = models.IntegerField(default=0)
    failed_count = models.IntegerField(default=0)
    error_code = models.TextField(null=True, blank=True)
    error_message = models.TextField(null=True, blank=True)

    class Meta:
        db_table = "jira_sync_run"


class ProjectMembership(models.Model):
    project = models.ForeignKey(
        JiraProject,
        on_delete=models.CASCADE,
        related_name="memberships",
    )
    module_user = models.ForeignKey(
        ModuleUser,
        on_delete=models.CASCADE,
        related_name="memberships",
        limit_choices_to={"role": ModuleUser.Role.INTERN},
    )

    class Meta:
        db_table = "jira_project_membership"
        constraints = [
            models.UniqueConstraint(
                fields=["project", "module_user"],
                name="jira_membership_unique",
            )
        ]

    def clean(self):
        if self.module_user_id and self.module_user.role != ModuleUser.Role.INTERN:
            raise ValidationError({"module_user": "Выберите практиканта."})

    def __str__(self):
        return f"{self.project}: {self.module_user.user.username}"


class ProjectSyncConfig(models.Model):
    project = models.OneToOneField(
        JiraProject,
        on_delete=models.CASCADE,
        related_name="sync_config",
    )
    board_id = models.PositiveBigIntegerField(unique=True)
    audience_field_id = models.CharField(max_length=128)
    team_option_id = models.CharField(max_length=128)
    # An optimistic token for Fedor's storage layer; never an access grant.
    audience_revision = models.PositiveBigIntegerField(default=0, editable=False)

    class Meta:
        db_table = "jira_project_sync_config"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(board_id__gt=0),
                name="jira_board_id_positive",
            )
        ]

    def clean(self):
        if (
            self.pk
            and self.option_bindings.filter(option_id=self.team_option_id).exists()
        ):
            raise ValidationError(
                {"team_option_id": "Этот вариант уже привязан к человеку."}
            )
        if not (self.audience_field_id or "").startswith("customfield_"):
            raise ValidationError({"audience_field_id": "Ожидается ID customfield_…"})

    def save(self, *args, **kwargs):
        from .audience import save_connection

        return save_connection(
            self, lambda: super(ProjectSyncConfig, self).save(*args, **kwargs)
        )

    def __str__(self):
        return f"{self.project} / board {self.board_id}"


class AudienceOptionBinding(models.Model):
    connection = models.ForeignKey(
        ProjectSyncConfig,
        on_delete=models.CASCADE,
        related_name="option_bindings",
    )
    option_id = models.CharField(max_length=128)
    module_user = models.ForeignKey(
        ModuleUser,
        on_delete=models.CASCADE,
        related_name="audience_bindings",
        limit_choices_to={"role": ModuleUser.Role.INTERN},
    )

    class Meta:
        db_table = "jira_audience_option_binding"
        constraints = [
            models.UniqueConstraint(
                fields=["connection", "option_id"],
                name="jira_audience_option_unique",
            )
        ]

    def clean(self):
        if self.module_user_id and self.module_user.role != ModuleUser.Role.INTERN:
            raise ValidationError({"module_user": "Выберите практиканта."})
        if self.connection_id and self.option_id == self.connection.team_option_id:
            raise ValidationError(
                {"option_id": "Вариант всей команды нельзя привязать к человеку."}
            )

    def save(self, *args, **kwargs):
        from .audience import save_binding

        return save_binding(
            self, lambda: super(AudienceOptionBinding, self).save(*args, **kwargs)
        )

    def __str__(self):
        return f"{self.connection}: {self.option_id} → {self.module_user.user.username}"


class JiraIssueRecipient(models.Model):
    issue = models.ForeignKey(JiraIssue, on_delete=models.CASCADE)
    module_user = models.ForeignKey(ModuleUser, on_delete=models.CASCADE)

    class Meta:
        db_table = "jira_issue_recipient"
        constraints = [
            models.UniqueConstraint(
                fields=["issue", "module_user"],
                name="jira_issue_recipient_unique",
            )
        ]


class BoardStatusOrder(models.Model):
    connection = models.ForeignKey(
        ProjectSyncConfig,
        on_delete=models.CASCADE,
        related_name="status_order",
    )
    status = models.ForeignKey(JiraStatus, on_delete=models.CASCADE)
    position = models.PositiveIntegerField()

    class Meta:
        db_table = "jira_board_status_order"
        ordering = ["position", "status_id"]
        constraints = [
            models.UniqueConstraint(
                fields=["connection", "status"],
                name="jira_board_status_unique",
            )
        ]


class AudienceReprocessRequest(models.Model):
    connection = models.ForeignKey(
        ProjectSyncConfig,
        on_delete=models.CASCADE,
        related_name="audience_requests",
    )
    issue = models.OneToOneField(
        JiraIssue,
        on_delete=models.CASCADE,
        related_name="audience_request",
    )
    access_version = models.PositiveBigIntegerField()
    reason = models.CharField(max_length=64)
    requested_at = models.DateTimeField(default=timezone.now)
    attempts = models.PositiveIntegerField(default=0)
    next_attempt_at = models.DateTimeField(default=timezone.now)
    last_error = models.CharField(max_length=64, blank=True, default="")

    class Meta:
        db_table = "jira_audience_reprocess_request"
        indexes = [
            models.Index(
                fields=["connection", "next_attempt_at"],
                name="jira_audience_retry_idx",
            )
        ]
