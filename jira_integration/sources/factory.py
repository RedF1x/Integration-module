"""Источники raw для одного общего конвейера нормализации и политики."""

import os
from pathlib import Path

from .base import SourceError
from .config import DataConfig

DEFAULT_MANIFEST = Path(__file__).resolve().parents[2] / "fixtures/raw/sprint2.json"


def get_source(*, connection=None):
    config = DataConfig.from_env(connection=connection)
    kind = os.environ.get("JIRA_SOURCE", "mock").lower()
    if kind == "mock":
        from .raw_file_source import RawFileSource

        source = RawFileSource(
            os.environ.get("JIRA_RAW_MANIFEST", DEFAULT_MANIFEST), config
        )
        if (
            connection is not None
            and source.manifest.get("audience_field_id") != connection.audience_field_id
        ):
            raise SourceError(
                "В mock нет поля аудитории проекта. Для Jira задайте JIRA_SOURCE=rest в worker."
            )
        return source
    if kind == "rest":
        from .rest_source import RestSource

        return RestSource(config)
    raise SourceError("Неизвестный JIRA_SOURCE; допустимы mock и rest")
