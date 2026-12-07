from pathlib import Path

import pytest

from lockdrill.adapters import get_adapter
from lockdrill.errors import ConfigError


def make(tmp_path: Path, files: dict[str, str]) -> Path:
    for name, sql in files.items():
        (tmp_path / name).write_text(sql)
    return tmp_path


def test_discovers_and_sorts(tmp_path):
    d = make(tmp_path, {"10_b.up.sql": "SELECT 1;", "2_a.up.sql": "SELECT 1;", "2_a.down.sql": "SELECT 1;", "README.md": "x"})
    ms = get_adapter("golang-migrate").discover(d)
    assert [m.version for m in ms] == [2, 10]
    assert ms[0].down_path is not None and ms[1].down_path is None


def test_down_without_up_is_an_error(tmp_path):
    d = make(tmp_path, {"3_a.down.sql": "SELECT 1;"})
    with pytest.raises(ConfigError):
        get_adapter("golang-migrate").discover(d)


def test_duplicate_titles_rejected(tmp_path):
    d = make(tmp_path, {"3_a.up.sql": "SELECT 1;", "3_b.down.sql": "SELECT 1;"})
    with pytest.raises(ConfigError):
        get_adapter("golang-migrate").discover(d)


def test_default_mode_is_one_transaction(tmp_path):
    d = make(tmp_path, {"1_a.up.sql": "CREATE TABLE a (id int);\nCREATE TABLE b (id int);"})
    a = get_adapter("golang-migrate")
    plan = a.plan(a.discover(d)[0])
    assert len(plan.units) == 1 and plan.units[0].transactional
    assert "implicit transaction" in plan.mode


def test_explicit_transaction_runs_as_written(tmp_path):
    d = make(tmp_path, {"1_a.up.sql": "BEGIN;\nCREATE TABLE a (id int);\nCOMMIT;"})
    a = get_adapter("golang-migrate")
    plan = a.plan(a.discover(d)[0])
    assert not plan.units[0].transactional and len(plan.statements) == 3


def test_multi_statement_mode_splits(tmp_path):
    d = make(tmp_path, {"1_a.up.sql": "CREATE TABLE a (id int);\nCREATE TABLE b (id int);"})
    a = get_adapter("golang-migrate", {"multi_statement": True})
    plan = a.plan(a.discover(d)[0])
    assert len(plan.units) == 2 and not any(u.transactional for u in plan.units)


def test_parser_split_respects_strings_and_dollar_quotes(tmp_path):
    sql = "INSERT INTO t VALUES ('a;b');\nCREATE FUNCTION f() RETURNS int LANGUAGE plpgsql AS $$ BEGIN RETURN 1; END $$;\n-- c; d\nSELECT 1;"
    d = make(tmp_path, {"1_a.up.sql": sql})
    a = get_adapter("golang-migrate")
    assert len(a.plan(a.discover(d)[0]).statements) == 3


def test_version_bookkeeping_sql():
    a = get_adapter("golang-migrate")
    assert any("CREATE TABLE IF NOT EXISTS schema_migrations" in q for q in a.tracking_sql())
    ops = a.set_version_sql(5, True)
    assert ops[0][0].startswith("TRUNCATE") and ops[1][1] == (5, True)


def test_unsafe_table_name_rejected():
    with pytest.raises(ConfigError):
        get_adapter("golang-migrate", {"table": "x; DROP TABLE y"})


def test_unknown_framework():
    with pytest.raises(ConfigError):
        get_adapter("flyway")
