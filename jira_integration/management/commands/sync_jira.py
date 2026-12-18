from django.core.management.base import BaseCommand, CommandError

from jira_integration.dto import parse_iso
from jira_integration.models import ProjectSyncConfig
from jira_integration.policy.audience import AudiencePolicy
from jira_integration.queueing.models import ProjectSyncCursor
from jira_integration.sources import get_source
from jira_integration.sources.base import SourceError
from jira_integration.sync.locking import SyncBusy
from jira_integration.sync.projects import project_step
from jira_integration.sync.service import run_sync

from .preview_audience import Command as Preview


class Command(BaseCommand):
    help = "Загружает задачи одного подключённого проекта из Jira или raw fixtures."

    def add_arguments(self, parser):
        parser.add_argument("--project", help="Ключ подключённого проекта Jira")
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--full", action="store_true")
        mode.add_argument("--incremental", action="store_true")
        parser.add_argument(
            "--since", help="ISO 8601 с часовым поясом; только incremental"
        )
        parser.add_argument(
            "--dry-run", action="store_true", help="без записи, с чтением правил"
        )

    def handle(self, *args, **options):
        source = None
        try:
            mode = "incremental" if options["incremental"] else "full"
            configs = ProjectSyncConfig.objects.select_related("project")
            if options["project"] or configs.exists():
                enabled = configs.filter(project__is_enabled=True)
                if options["project"]:
                    enabled = enabled.filter(project__project_key=options["project"])
                choices = list(enabled[:2])
                if len(choices) != 1:
                    raise CommandError("Укажите один включённый проект через --project")
                if options["since"] or (options["dry_run"] and options["incremental"]):
                    raise CommandError(
                        "Для предпросмотра используйте --full --dry-run. Границу изменений хранит курсор проекта."
                    )
                cfg = choices[0]
                source = get_source(connection=cfg)
                if options["dry_run"]:
                    if source.catalog().project.jira_id != cfg.project.jira_id:
                        raise CommandError("Проверьте ID проекта")
                    known = dict(
                        cfg.option_bindings.values_list("option_id", "module_user_id")
                    )
                    Preview(stdout=self.stdout).preview(
                        source, AudiencePolicy(cfg), known
                    )
                    return
                more = project_step(cfg.pk, source, mode=mode)
                while (
                    more
                    and ProjectSyncCursor.objects.filter(
                        pk=cfg.pk, run__isnull=False
                    ).exists()
                ):
                    more = project_step(cfg.pk, source)
                state = ProjectSyncCursor.objects.get(pk=cfg.pk)
                if state.run_id:
                    raise CommandError(
                        "Проход отложен. Воркер продолжит с сохранённой страницы."
                    )
                run = cfg.sync_runs.latest("pk")
                if run.status != "success":
                    raise CommandError(f"Ошибка синхронизации: {run.error_code}")
                self.stdout.write(
                    f"{cfg.project.project_key} {run.mode} success: создано {run.created_count}, обновлено {run.updated_count}, удалено {run.deleted_count}"
                )
                return
            since = parse_iso(options["since"]) if options["since"] else None
            source = get_source()
            result = run_sync(source, mode, dry_run=options["dry_run"], since=since)
        except CommandError:
            raise
        except (SyncBusy, SourceError) as exc:
            raise CommandError(str(exc)) from None
        except Exception as exc:
            # В CLI тоже исключаем вложенный HTTP traceback с входными данными.
            raise CommandError(f"Sync не запущен: {type(exc).__name__}") from None
        finally:
            if source is not None:
                source.close()
        prefix = "dry-run " if options["dry_run"] else ""
        self.stdout.write(
            f"{prefix}{result.status}: обработано {result.processed}, "
            f"создано {result.created}, обновлено {result.updated}, "
            f"удалено {result.deleted}, запрещено {result.denied}, ошибок {result.failed}"
        )
        if result.failed:
            self.stderr.write("; ".join(result.errors))
            raise CommandError("Синхронизация завершилась с ошибками")
