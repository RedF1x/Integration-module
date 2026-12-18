"""Мастер подключения. Админка работает только с локальными данными."""

from datetime import timedelta

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from .models import (
    AudienceOptionBinding,
    JiraProject,
    ModuleUser,
    ProjectMembership,
    ProjectSyncConfig,
)
from .queueing.models import ProjectLookup
from .sources.project_lookup import KEY


class KeyForm(forms.Form):
    key = forms.RegexField(
        regex=rf"^{KEY}$",
        max_length=64,
        label="Ключ проекта",
        widget=forms.TextInput(attrs={"placeholder": "GAMMA", "autofocus": True}),
        error_messages={"invalid": "Введите ключ проекта, например GAMMA."},
    )


def enqueue_lookup(item):
    from .queueing.tasks import lookup_project

    lookup_project.defer(lookup_id=str(item.pk))


def interns():
    return (
        ModuleUser.objects.filter(
            role=ModuleUser.Role.INTERN, is_active=True, user__is_active=True
        )
        .select_related("user")
        .order_by("user__username")
    )


class ConnectForm(forms.Form):
    def __init__(self, result, field_id, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.field_id = field_id
        self.audience = result["fields"][field_id]
        boards = [(b["id"], b["name"] + " · " + b["id"]) for b in result["boards"]]
        self.fields["board"] = forms.ChoiceField(
            label="Доска",
            choices=boards if len(boards) == 1 else [("", "Выберите доску"), *boards],
        )
        users = [(str(m.pk), m.user.username) for m in interns()]
        self.fields["members"] = forms.MultipleChoiceField(
            label="Дополнительные участники команды",
            required=False,
            choices=users,
            widget=forms.CheckboxSelectMultiple,
            help_text="Они увидят общие задачи. Выбранные ниже получатели входят в команду автоматически.",
        )
        for option, name in self.audience["options"].items():
            if option != self.audience["team"]:
                self.fields["person_" + option] = forms.ChoiceField(
                    label=name, required=False, choices=[("", "Без привязки"), *users]
                )

    @property
    def bindings(self):
        return {
            k[7:]: int(v)
            for k, v in self.cleaned_data.items()
            if k.startswith("person_") and v
        }

    def clean(self):
        data = super().clean()
        if len(set(self.bindings.values())) != len(self.bindings):
            raise ValidationError("Одному практиканту выберите только один вариант.")
        return data


@transaction.atomic
def save_project(item, form):
    fresh = (
        ProjectLookup.objects.select_for_update()
        .filter(
            pk=item.pk,
            owner=item.owner,
            created__gt=timezone.now() - timedelta(minutes=15),
        )
        .first()
    )
    if not fresh or fresh.result != item.result:
        raise ValidationError("Поиск устарел. Повторите его.")
    members = {int(i) for i in form.cleaned_data["members"]} | set(
        form.bindings.values()
    )
    if members != set(
        interns()
        .select_for_update()
        .filter(pk__in=members)
        .values_list("pk", flat=True)
    ):
        raise ValidationError("Состав практикантов изменился. Повторите выбор.")
    project = JiraProject.objects.create(
        project_key=item.key,
        jira_id=item.result["id"],
        name=item.result["name"],
        is_enabled=True,
    )
    cfg = ProjectSyncConfig.objects.create(
        project=project,
        board_id=int(form.cleaned_data["board"]),
        audience_field_id=form.field_id,
        team_option_id=form.audience["team"],
    )
    ProjectMembership.objects.bulk_create(
        [ProjectMembership(project=project, module_user_id=pk) for pk in members]
    )
    for option, user_id in form.bindings.items():
        AudienceOptionBinding.objects.create(
            connection=cfg, option_id=option, module_user_id=user_id
        )
    fresh.delete()


@require_http_methods(["GET", "POST"])
def connect_project(request, lookup_id=None):
    if not request.user.is_superuser:
        raise PermissionDenied
    context = {**admin.site.each_context(request), "title": "Подключить проект Jira"}
    template = "jira_integration/admin/connect.html"
    if lookup_id is None:
        form = KeyForm(
            {"key": request.POST.get("key", "").strip().upper()}
            if request.method == "POST"
            else None
        )
        if form.is_valid():
            key = form.cleaned_data["key"]
            item = ProjectLookup.objects.create(owner=request.user, key=key)
            try:
                enqueue_lookup(item)
            except Exception:
                item.delete()
                form.add_error(
                    None, "Очередь недоступна. Проверьте запуск воркера и PostgreSQL."
                )
            else:
                return redirect("admin:jira_connect_result", lookup_id=item.pk)
        return render(request, template, {**context, "key_form": form})
    item = get_object_or_404(ProjectLookup, pk=lookup_id, owner=request.user)
    context["item"] = item
    age = timezone.now() - item.created
    if age >= timedelta(minutes=15):
        context["error"] = "Настройки устарели. Запустите поиск ещё раз."
    elif item.error:
        context["error"] = item.error
    elif item.result is None:
        if age > timedelta(seconds=90):
            context["error"] = (
                "Нет ответа от воркера. Проверьте очередь и повторите поиск."
            )
        else:
            context["pending"] = True
    else:
        result = item.result
        existing = JiraProject.objects.filter(
            Q(project_key=item.key) | Q(jira_id=result["id"])
        ).first()
        if existing:
            context["existing"] = existing
        else:
            fields = result["fields"]
            fid = request.GET.get("field")
            if len(fields) == 1:
                fid = next(iter(fields))
            if fid in fields:
                form = ConnectForm(
                    result, fid, request.POST if request.method == "POST" else None
                )
                if form.is_valid():
                    try:
                        save_project(item, form)
                    except (ValidationError, IntegrityError):
                        form.add_error(
                            None,
                            "Сохранение отменено. Проверьте дубликаты проекта, доску и участников, затем повторите поиск.",
                        )
                    else:
                        messages.success(
                            request,
                            f"{item.key} подключён. Воркер автоматически запустит первую загрузку.",
                        )
                        return redirect("admin:jira_integration_jiraproject_changelist")
                context["form"] = form
    return render(request, template, context)
