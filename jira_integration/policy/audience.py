"""Варианты поля Jira интерпретируются только внутри одного подключения."""

import re
from dataclasses import dataclass, replace

from .rules import Policy, Rule

PUBLISH_LABEL = "intern-visible"


def valid_id(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[1-9][0-9]*", value))


@dataclass(frozen=True)
class AudienceDecision:
    jira_id: str
    project_key: str
    publication_allowed: bool
    mode: str
    field_id: str
    option_ids: tuple[str, ...]
    error_code: str | None = None

    def resolve(self, bindings):
        """bindings содержит только пары option_id → module_user_id этого проекта."""
        if self.mode != "selected":
            return self, ()
        if not self.option_ids or any(not bindings.get(i) for i in self.option_ids):
            return replace(self, mode="closed", error_code="unknown_option"), ()
        return self, tuple(sorted({bindings[i] for i in self.option_ids}))


class AudiencePolicy:
    def __init__(self, connection, fields=()):
        self.project_key = connection.project.project_key
        self.field_id = connection.audience_field_id
        self.team_id = connection.team_option_id
        if (
            not isinstance(self.field_id, str)
            or not re.fullmatch(r"customfield_[0-9]+", self.field_id)
            or not valid_id(self.team_id)
        ):
            raise ValueError("Неверные настройки аудитории")
        self.enabled = connection.project.is_enabled
        self.fields = tuple(
            f for f in fields if f.jira_id != self.field_id and f.purpose == "display"
        )
        self.public = Policy(self.enabled, self.fields, (Rule("label", PUBLISH_LABEL),))

    @property
    def field_ids(self):
        return (*self.public.field_ids, self.field_id)

    def public_labels(self, labels):
        return self.public.public_labels(labels)

    def display_fields(self, raw_fields):
        return self.public.display_fields(raw_fields)

    def evaluate(self, raw):
        identity = raw["id"]
        if not valid_id(identity):
            raise ValueError("Некорректный ID задачи")
        fields = raw.get("fields")
        fields = fields if isinstance(fields, dict) else {}
        project = fields.get("project")
        labels = fields.get("labels")
        valid_labels = isinstance(labels, list) and all(
            isinstance(v, str) for v in labels
        )
        published = valid_labels and PUBLISH_LABEL in labels
        options = fields.get(self.field_id)
        ids = set()
        malformed = options is not None and not isinstance(options, list)
        if isinstance(options, list):
            for item in options:
                if isinstance(item, dict) and valid_id(item.get("id")):
                    ids.add(item["id"])
                else:
                    malformed = True

        def decision(mode, error=None):
            return AudienceDecision(
                identity,
                self.project_key,
                published,
                mode,
                self.field_id,
                tuple(sorted(ids)),
                error,
            )

        if not isinstance(project, dict) or project.get("key") != self.project_key:
            return decision("closed", "wrong_project")
        key = raw.get("key")
        if not isinstance(key, str) or not re.fullmatch(
            re.escape(self.project_key) + r"-[0-9]+", key
        ):
            return decision("closed", "invalid_key")
        if not valid_labels:
            return decision("closed", "invalid_labels")
        if not self.enabled or not published:
            return decision("closed")
        if self.field_id not in fields:
            return decision("closed", "missing_field")
        if malformed:
            return decision("closed", "invalid_options")
        if not ids:
            return decision("closed", "empty_audience")
        if self.team_id in ids:
            if len(ids) != 1:
                return decision("closed", "mixed_audience")
            return decision("team")
        return decision("selected")
