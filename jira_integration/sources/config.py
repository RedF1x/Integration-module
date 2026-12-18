"""Настройки слоя А. Читаются из окружения после загрузки Django settings."""

import os
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from .base import SourceError


@dataclass(frozen=True)
class DataConfig:
    project_key: str = "SCRUM"
    board_id: int = 1
    descriptions: bool = False
    comments: bool = False
    overlap_seconds: int = 300
    priority_ids: tuple[str, ...] = ("1", "2", "3", "4", "5")

    def __post_init__(self):
        if not isinstance(self.project_key, str) or not re.fullmatch(
            r"[A-Z][A-Z0-9_]*", self.project_key
        ):
            raise SourceError("Некорректный ключ проекта")
        if type(self.board_id) is not int or self.board_id <= 0:
            raise SourceError("Некорректный ID доски")
        if not 60 <= self.overlap_seconds <= 86400:
            raise SourceError("JIRA_OVERLAP_SECONDS: допустимо 60..86400")
        if (
            not self.priority_ids
            or len(set(self.priority_ids)) != len(self.priority_ids)
            or not all(p.isdigit() for p in self.priority_ids)
        ):
            raise SourceError(
                "JIRA_PRIORITY_IDS: нужен список уникальных ID по убыванию важности"
            )

    @classmethod
    def from_env(cls, *, connection=None):
        def flag(name):
            value = os.environ.get(name, "false").lower()
            if value not in {"true", "false"}:
                raise SourceError(f"{name}: требуется true или false")
            return value == "true"

        try:
            if connection is None:
                # Прежний загрузчик умеет записывать только этот проект.
                if (
                    os.environ.get("JIRA_PROJECT_KEYS", "SCRUM") != "SCRUM"
                    or int(os.environ.get("JIRA_BOARD_ID", "1")) != 1
                    or os.environ.get("OWNER_SOURCE", "assignee") != "assignee"
                ):
                    raise SourceError("Для других проектов требуется ProjectSyncConfig")
                project_key, board_id = "SCRUM", 1
            else:
                project_key = connection.project.project_key
                board_id = connection.board_id
            return cls(
                project_key=project_key,
                board_id=board_id,
                descriptions=flag("JIRA_INCLUDE_DESCRIPTION"),
                comments=flag("JIRA_INCLUDE_COMMENTS"),
                overlap_seconds=int(os.environ.get("JIRA_OVERLAP_SECONDS", "300")),
                priority_ids=tuple(
                    os.environ.get("JIRA_PRIORITY_IDS", "1,2,3,4,5").split(",")
                ),
            )
        except ValueError:
            raise SourceError("Некорректное числовое значение настройки Jira") from None


def api_url(value):
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise SourceError("JIRA_API_URL: требуется HTTPS URL без учётных данных")
    return value.rstrip("/")
