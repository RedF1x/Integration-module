"""Чтение Jira без записи в базу и без запуска очереди."""

from collections import Counter
from types import SimpleNamespace

from django.core.management.base import BaseCommand, CommandError

from jira_integration.normalizer.issues import normalize
from jira_integration.policy.audience import AudiencePolicy, valid_id
from jira_integration.sources.base import SourceError
from jira_integration.sources.config import DataConfig
from jira_integration.sources.rest_source import RestSource


class Command(BaseCommand):
    help = (
        "Проверка аудитории проекта через Jira REST. Привязки только для этого запуска."
    )
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument("--project", required=True)
        parser.add_argument("--board", type=int, required=True)
        parser.add_argument("--field", required=True)
        parser.add_argument("--team", required=True)
        parser.add_argument(
            "--option",
            action="append",
            default=[],
            help="ID известного варианта практиканта. Можно повторять.",
        )

    def handle(self, **args):
        connection = SimpleNamespace(
            project=SimpleNamespace(project_key=args["project"], is_enabled=True),
            board_id=args["board"],
            audience_field_id=args["field"],
            team_option_id=args["team"],
        )
        options = args["option"]
        if args["team"] in options or not all(valid_id(x) for x in options):
            raise CommandError("Проверьте ID вариантов практикантов")
        # Здесь считаем варианты, без предположений о реальных ID пользователей в БД.
        known = {value: value for value in options}
        try:
            policy = AudiencePolicy(connection)
            config = DataConfig.from_env(connection=connection)
            source = RestSource(config)
            try:
                self.preview(source, policy, known)
            finally:
                source.close()
        except (ValueError, KeyError, TypeError, SourceError) as exc:
            raise CommandError(f"Ошибка чтения Jira ({type(exc).__name__})") from None

    def preview(self, source, policy, known):
        catalog = source.catalog()
        counts = Counter()
        invalid = 0
        for row in source.raw_issues(extra_fields=policy.field_ids):
            decision, selected = policy.evaluate(row).resolve(known)
            counts[decision.mode] += 1
            if decision.mode != "closed":
                try:
                    normalize(row, catalog, policy, source.config)
                except (KeyError, ValueError, TypeError, AttributeError):
                    invalid += 1
                    self.stdout.write(f"{decision.jira_id} invalid_card")
                    continue
            self.stdout.write(
                f"{row.get('key')} {decision.mode} {decision.error_code or ''} options={len(selected)}"
            )
        self.stdout.write(
            f"total={sum(counts.values())} team={counts['team']} selected={counts['selected']} closed={counts['closed']} invalid={invalid}"
        )
        if invalid:
            raise CommandError("Ошибки нормализации карточек")
