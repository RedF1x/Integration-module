"""Чтение метаданных Jira для мастера подключения, без загрузки карточек."""

import os
import re
from contextlib import closing

from .auth import BasicTokenAuth
from .base import SourceError
from .http import JiraHTTP, JiraStatusError, RetryLater

KEY = r"[A-Z][A-Z0-9_]{0,63}"
FIELD_NAME = "кому показать"
TEAM_NAME = "вся команда проекта"


class LookupProblem(Exception):
    pass


def number(value):
    if not re.fullmatch(r"[1-9][0-9]{0,17}", str(value)):
        raise ValueError
    return str(value)


def name(row):
    value = row["name"]
    if not isinstance(value, str) or not value.strip():
        raise ValueError
    return value.strip()


def pages(http, path, key, **params):
    start = 0
    for _ in range(50):
        page = http.request(
            "GET", path, params={**params, "startAt": start, "maxResults": 50}
        )
        rows = page[key]
        if page["startAt"] != start or not isinstance(rows, list):
            raise ValueError
        yield from rows
        start += len(rows)
        if page.get("isLast") is True or start == page.get("total"):
            return
        if not rows or start > page.get("total", start):
            raise ValueError
    raise LookupProblem("Слишком много страниц метаданных. Проверьте проект.")


def find_boards(http, project):
    boards = []
    for row in pages(
        http, "/rest/agile/1.0/board", "values", projectKeyOrId=project["key"]
    ):
        if row.get("type") not in {"scrum", "simple"}:
            continue
        if (row.get("location") or {}).get("projectKey") != project["key"]:
            continue
        board_id = number(row["id"])
        path = f"/rest/agile/1.0/board/{board_id}"
        try:
            config = http.request("GET", path + "/configuration")
            location = config.get("location") or {}
            if (
                location.get("type") != "project"
                or location.get("key") != project["key"]
                or str(location.get("id")) != str(project["id"])
                or number(config["id"]) != board_id
            ):
                continue
            active = list(pages(http, path + "/sprint", "values", state="active"))
            if len(active) <= 1:
                boards.append({"id": board_id, "name": name(row)})
        except JiraStatusError as exc:
            if exc.status not in (400, 403, 404):
                raise
    if not boards:
        raise LookupProblem(
            "Нет доступной доски проекта с поддержкой спринтов. Проверьте права и число активных спринтов."
        )
    return boards


def find_fields(http, key):
    path = f"/rest/api/3/issue/createmeta/{key}/issuetypes"
    fields = {}
    for kind in pages(http, path, "issueTypes"):
        type_path = path + "/" + number(kind["id"])
        for field in pages(http, type_path, "fields"):
            if name(field).casefold() != FIELD_NAME:
                continue
            schema = field["schema"]
            if schema.get("type") != "array" or schema.get("items") != "option":
                continue
            fid = field["fieldId"]
            if not re.fullmatch(r"customfield_[0-9]+", fid):
                raise ValueError
            options = {}
            for opt in field.get("allowedValues", []):
                if opt.get("disabled"):
                    continue
                oid = number(opt["id"])
                value = opt["value"]
                if oid in options or not isinstance(value, str) or not value.strip():
                    raise ValueError
                options[oid] = value.strip()
            teams = [i for i, label in options.items() if label.casefold() == TEAM_NAME]
            if len(teams) != 1:
                raise LookupProblem(
                    "В «Кому показать» нужен ровно один вариант «Вся команда проекта»."
                )
            item = fields.setdefault(
                fid, {"options": options, "team": teams[0], "types": []}
            )
            if item["options"] != options:
                raise LookupProblem(
                    "У поля разные варианты для разных типов задач. Согласуйте их в Jira."
                )
            item["types"].append(name(kind))
    if not fields:
        raise LookupProblem(
            "В настройках типа задачи добавьте поле «Кому показать» с флажками. Проверьте права на просмотр полей создания задачи."
        )
    return fields


def lookup(key):
    if not re.fullmatch(KEY, key):
        raise LookupProblem("Проверьте ключ проекта.")
    try:
        if os.getenv("JIRA_SOURCE") != "rest":
            raise LookupProblem("Воркер не подключён к Jira REST.")
        client = JiraHTTP(
            os.getenv("JIRA_API_URL") or os.getenv("JIRA_BASE_URL", ""),
            BasicTokenAuth(os.getenv("JIRA_EMAIL"), os.getenv("JIRA_API_TOKEN")),
            retries=0,
            timeout=(4, 10),
        )
        with closing(client) as http:
            project = http.request("GET", f"/rest/api/3/project/{key}")
            if project["key"] != key:
                raise LookupProblem("Ключ проекта изменился. Укажите актуальный ключ.")
            return {
                "id": number(project["id"]),
                "name": name(project),
                "boards": find_boards(http, project),
                "fields": find_fields(http, key),
            }
    except JiraStatusError as exc:
        raise LookupProblem(
            {
                401: "Jira не приняла учётные данные воркера.",
                403: "Нет доступа к проекту или настройкам задач.",
                404: "Проект или его настройки недоступны. Проверьте ключ и права.",
            }.get(exc.status, "Ошибка ответа Jira. Повторите поиск позже.")
        ) from None
    except RetryLater:
        raise LookupProblem(
            "Достигнут лимит запросов Jira. Повторите поиск позже."
        ) from None
    except (SourceError, ValueError, KeyError, TypeError, AttributeError):
        raise LookupProblem(
            "Не удалось получить полные настройки из Jira. Проверьте подключение и повторите поиск."
        ) from None
