from pathlib import Path

import pytest

from lockdrill.adapters import get_adapter
from lockdrill.rules import lint_plans


def lint(tmp_path: Path, sql: str, **opts):
    d = tmp_path / "m"
    d.mkdir(exist_ok=True)
    (d / "000002_x.up.sql").write_text(sql)
    a = get_adapter("golang-migrate", opts)
    return lint_plans([a.plan(m) for m in a.discover(d)])


def rules(findings):
    return sorted({f.rule for f in findings})


@pytest.mark.parametrize(
    "sql, expected",
    [
        ("CREATE INDEX i ON orders (status);", ["LD001"]),
        ("CREATE INDEX CONCURRENTLY i ON orders (status);", []),
        ("ALTER TABLE orders ADD COLUMN r uuid DEFAULT gen_random_uuid();", ["LD002", "LD010"]),
        ("ALTER TABLE orders ADD COLUMN n bigserial;", ["LD002", "LD010"]),
        ("ALTER TABLE orders ADD COLUMN note text DEFAULT 'x';", ["LD010"]),
        ("ALTER TABLE orders ADD COLUMN created timestamptz DEFAULT now();", ["LD010"]),
        ("ALTER TABLE orders ADD COLUMN n int NOT NULL;", ["LD010", "LD013"]),
        ("ALTER TABLE orders ALTER COLUMN total TYPE bigint;", ["LD003", "LD010"]),
        ("ALTER TABLE orders ALTER COLUMN status SET NOT NULL;", ["LD004", "LD010"]),
        ("ALTER TABLE orders ADD CONSTRAINT f FOREIGN KEY (c) REFERENCES customers (id);", ["LD005", "LD010"]),
        ("ALTER TABLE orders ADD CONSTRAINT f FOREIGN KEY (c) REFERENCES customers (id) NOT VALID;", ["LD010"]),
        ("ALTER TABLE orders ADD CONSTRAINT c CHECK (total > 0);", ["LD006", "LD010"]),
        ("ALTER TABLE orders ADD CONSTRAINT c CHECK (total > 0) NOT VALID;", ["LD010"]),
        ("ALTER TABLE orders ADD CONSTRAINT u UNIQUE (ref);", ["LD007", "LD010"]),
        ("ALTER TABLE orders ADD CONSTRAINT u UNIQUE USING INDEX orders_ref_idx;", ["LD010"]),
        ("ALTER TABLE customers RENAME COLUMN name TO full_name;", ["LD008", "LD010"]),
        ("ALTER TABLE customers RENAME TO clients;", ["LD008", "LD010"]),
        ("ALTER TABLE customers DROP COLUMN name;", ["LD009", "LD010"]),
        ("DROP TABLE legacy;", ["LD009", "LD010"]),
        ("TRUNCATE legacy;", ["LD009", "LD010"]),
        ("VACUUM FULL orders;", ["LD010", "LD012"]),
        ("UPDATE orders SET status = 'x';", ["LD014"]),
        ("UPDATE orders SET status = 'x' WHERE id < 100;", []),
        ("REFRESH MATERIALIZED VIEW stats;", ["LD010", "LD015"]),
        ("REFRESH MATERIALIZED VIEW CONCURRENTLY stats;", []),
        ("SELECT 1;", []),
    ],
)
def test_single_statement_rules(tmp_path, sql, expected):
    assert rules(lint(tmp_path, sql)) == sorted(set(expected))


def test_lock_timeout_suppresses_ld010(tmp_path):
    f = lint(tmp_path, "SET lock_timeout = '2s';\nALTER TABLE customers RENAME COLUMN name TO full_name;")
    assert rules(f) == ["LD008"]


def test_new_tables_are_exempt(tmp_path):
    f = lint(tmp_path, "CREATE TABLE t (id int);\nCREATE INDEX ON t (id);\nALTER TABLE t ADD COLUMN x uuid DEFAULT gen_random_uuid();")
    assert f == []


def test_concurrently_in_multi_statement_file_flags_ld011(tmp_path):
    f = lint(tmp_path, "SET lock_timeout='1s';\nCREATE INDEX CONCURRENTLY i ON orders (status);")
    assert "LD011" in rules(f)


def test_multi_statement_mode_warns_about_naive_split(tmp_path):
    sql = "CREATE FUNCTION f() RETURNS int LANGUAGE sql AS $$ SELECT 1; $$;\nSELECT 2;"
    f = lint(tmp_path, sql, multi_statement=True)
    assert "LD101" in rules(f)


def test_findings_carry_explanations(tmp_path):
    (f,) = lint(tmp_path, "CREATE INDEX i ON orders (status);")
    assert f.lock == "SHARE" and f.safer and f.docs.startswith("https://www.postgresql.org/")
    assert f.migration == "2_x.up" and f.statement == 0
