from contextlib import ExitStack, contextmanager
from contextvars import ContextVar

from django.db import connection

LOCK_ID = 7291041182701
_held = ContextVar("jira_sync_lock", default=False)


class SyncBusy(RuntimeError):
    pass


@contextmanager
def _advisory(key, *, shared=False):
    acquire = (
        "SELECT pg_try_advisory_lock_shared(%s)"
        if shared
        else "SELECT pg_try_advisory_lock(%s)"
    )
    release = (
        "SELECT pg_advisory_unlock_shared(%s)"
        if shared
        else "SELECT pg_advisory_unlock(%s)"
    )
    with connection.cursor() as cursor:
        cursor.execute(acquire, [key])
        if not cursor.fetchone()[0]:
            raise SyncBusy("Синхронизация уже выполняется")
    try:
        yield
    finally:
        with connection.cursor() as cursor:
            cursor.execute(release, [key])


@contextmanager
def sync_lock(connection_id=None):
    """Session lock: не держит транзакцию открытой во время HTTP."""
    if connection.vendor != "postgresql":
        raise RuntimeError(
            "Запись sync требует PostgreSQL; для просмотра есть --dry-run"
        )
    if _held.get():
        raise SyncBusy("Синхронизация уже выполняется")
    if connection_id is not None and (
        type(connection_id) is not int or connection_id < 1
    ):
        raise ValueError("Неверный ID подключения")
    with ExitStack() as locks:
        # Старый общий запуск исключает все проектные, разные проекты совместимы.
        locks.enter_context(_advisory(LOCK_ID, shared=connection_id is not None))
        if connection_id is not None:
            locks.enter_context(_advisory(-connection_id))
        token = _held.set(True)
        try:
            yield
        finally:
            _held.reset(token)
