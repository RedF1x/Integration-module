import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.core.management import call_command
from django.db import connection

from jira_integration.normalizer.issues import normalize
from jira_integration.policy.audience import AudiencePolicy
from jira_integration.policy.rules import Field
from jira_integration.sources.base import SourceError
from jira_integration.sources.config import DataConfig
from jira_integration.sources.rest_source import RestSource
from jira_integration.sync.locking import LOCK_ID, sync_lock

RAW = Path(__file__).resolve().parents[2] / "fixtures/raw"
FIELD = "customfield_10079"
KNOWN = {"10021": 1, "10022": 2, "10023": 3}


def fixture(name):
    return json.loads((RAW / (name + ".json")).read_text(encoding="utf-8"))


def settings_for(key="SCRUM", board=1):
    return SimpleNamespace(
        project=SimpleNamespace(project_key=key, is_enabled=True),
        board_id=board,
        audience_field_id=FIELD,
        team_option_id="10020",
    )


@pytest.mark.parametrize(
    ("name", "mode", "users"),
    [
        ("empty", "closed", ()),
        ("team", "team", ()),
        ("single", "selected", (1,)),
        ("pair", "selected", (1, 2)),
    ],
)
def test_recorded_jira_variants(name, mode, users):
    row = fixture("audience_scrum")[name]
    assert row["fields"]["assignee"] is None
    d, recipients = AudiencePolicy(settings_for()).evaluate(row).resolve(KNOWN)
    assert d.publication_allowed and (d.mode, recipients) == (mode, users)


@pytest.mark.parametrize(
    "values,error",
    [
        ([], "empty_audience"),
        ({"id": "10020"}, "invalid_options"),
        ([{"id": 10020}], "invalid_options"),
        ([{"id": "10021"}, None], "invalid_options"),
        ([{"id": "10020"}, {"id": "10021"}], "mixed_audience"),
        ([{"id": "10021"}, {"id": "999"}], "unknown_option"),
        ([{"value": "Вся команда проекта"}], "invalid_options"),
    ],
)
def test_invalid_never_partially_visible(values, error):
    row = fixture("audience_scrum")["team"]
    row["fields"][FIELD] = values
    d, users = AudiencePolicy(settings_for()).evaluate(row).resolve(KNOWN)
    assert d.mode == "closed" and d.error_code == error and not users
    if error == "unknown_option":
        assert set(d.option_ids) == {"10021", "999"}


@pytest.mark.parametrize(
    "labels",
    [[], None, "intern-visible", ["intern-visible", False], ["intern-visible-2"]],
)
def test_mandatory_label(labels):
    row = fixture("audience_scrum")["team"]
    row["fields"]["labels"] = labels
    d = AudiencePolicy(settings_for()).evaluate(row)
    assert d.mode == "closed" and not d.publication_allowed


def test_only_current_project_and_current_membership_mapping():
    row = fixture("audience_scrum")["single"]
    row["fields"][FIELD] *= 2
    policy = AudiencePolicy(settings_for())
    assert policy.evaluate(row).resolve(KNOWN)[1] == (1,)
    assert policy.evaluate(row).resolve({})[0].mode == "closed"
    other = AudiencePolicy(settings_for("ALPHA", 2))
    assert other.evaluate(row).mode == "closed"
    row["fields"]["project"]["key"] = "ALPHA"
    assert other.evaluate(row).mode == "closed"
    row["key"] = "ALPHA-1"
    assert other.evaluate(row).resolve({"10021": 8})[1] == (8,)
    del row["fields"][FIELD]
    assert other.evaluate(row).error_code == "missing_field"


def test_service_fields_are_private(raw_source):
    policy = AudiencePolicy(settings_for(), [Field(FIELD, "display", "string")])
    raw = fixture("issue_active")
    raw["fields"][FIELD] = [{"id": "10020"}]
    raw["fields"]["assignee"] = None
    dto = normalize(raw, raw_source.catalog(), policy, raw_source.config)
    assert policy.evaluate(raw).mode == "team"
    assert FIELD not in dto.custom_fields and "intern-visible" not in dto.labels
    assert dto.assignee is None and policy.field_ids == (FIELD,)


@pytest.mark.parametrize(
    "project,board", [('X" OR key = "Y', 1), ("ABC", 0), ("ABC", True), ("../X", 2)]
)
def test_scope_validation(project, board):
    with pytest.raises(SourceError):
        DataConfig.from_env(connection=settings_for(project, board))


def test_second_project_jql_and_detail(raw_source):
    cfg = DataConfig.from_env(connection=settings_for("ALPHA", 8))
    http = Mock()
    source = RestSource(cfg, http=http)
    source._catalog = raw_source.catalog()
    http.request.return_value = {"issues": [], "isLast": True}
    source.issue_page(None, None, extra_fields=(FIELD,))
    body = http.request.call_args.kwargs["json"]
    assert body["jql"] == 'project = "ALPHA" ORDER BY key ASC'
    assert FIELD in body["fields"] and body["maxResults"] == 50
    with pytest.raises(SourceError):
        source.raw_issue_detail("SCRUM-22")
    http.request.return_value = {"key": "SCRUM-22"}
    with pytest.raises(SourceError):
        source.raw_issue_detail("ALPHA-22")


def test_cross_project_board_rejected(raw_source, monkeypatch):
    board = fixture("board_configuration")
    board["location"]["key"] = "OTHER"
    read = raw_source._read
    monkeypatch.setattr(
        raw_source,
        "_read",
        lambda name: board if name == raw_source.manifest["board"] else read(name),
    )
    with pytest.raises(SourceError):
        raw_source.catalog()


def test_preview_is_read_only(monkeypatch, raw_source, capsys):
    source = Mock(config=raw_source.config)
    source.catalog.return_value = raw_source.catalog()
    row = fixture("issue_active")
    row["fields"][FIELD] = [{"id": "10021"}]
    source.raw_issues.return_value = [row]
    monkeypatch.setattr(
        "jira_integration.management.commands.preview_audience.RestSource",
        lambda config: source,
    )
    call_command(
        "preview_audience",
        "--project",
        "SCRUM",
        "--board",
        "1",
        "--field",
        FIELD,
        "--team",
        "10020",
        "--option",
        "10021",
    )
    source.raw_issues.assert_called_once_with(extra_fields=(FIELD,))
    source.close.assert_called_once()
    output = capsys.readouterr().out
    assert "selected=1" in output and row["fields"]["summary"] not in output


def test_alternate_catalog_uses_scoped_endpoints():
    project = fixture("project")
    project.update(key="BETA", id="777")
    board = fixture("board_configuration")
    board["id"] = 7
    board["location"].update(key="BETA", id="777")
    routes = {
        "/rest/api/3/myself": fixture("myself"),
        "/rest/api/3/project/BETA": project,
        "/rest/api/3/field": fixture("fields"),
        "/rest/agile/1.0/board/7/configuration": board,
        "/rest/api/3/project/BETA/statuses": fixture("project_statuses"),
    }
    http = Mock()
    http.request.side_effect = lambda method, path: routes[path]
    source = RestSource(DataConfig("BETA", 7), http=http)
    source._list = Mock(
        side_effect=lambda path: {
            "/rest/agile/1.0/board/7/sprint": [],
            "/rest/api/3/priority/search": fixture("priorities")["values"],
        }[path]
    )
    assert source.catalog().project.key == "BETA"


@pytest.mark.django_db(transaction=True)
def test_project_locks_independent():
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL advisory locks")
    other = connection.copy()
    try:
        with sync_lock(4), other.cursor() as cur:
            cur.execute(
                "SELECT pg_try_advisory_xact_lock(%s),pg_try_advisory_xact_lock_shared(%s)",
                [LOCK_ID, LOCK_ID],
            )
            assert cur.fetchone() == (False, True)
            cur.execute(
                "SELECT pg_try_advisory_xact_lock(-4),pg_try_advisory_xact_lock(-5)"
            )
            assert cur.fetchone() == (False, True)
        with other.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_xact_lock(-4)")
            assert cur.fetchone() == (True,)
    finally:
        other.close()
