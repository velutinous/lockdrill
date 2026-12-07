from lockdrill.importer import import_schema
from lockdrill.redact import Redactor


def test_builtin_redaction():
    r = Redactor(secrets=["hunter2-very-secret"])
    s = r.text("postgresql://app:pa55word@db:5432/x password=abc123 token: xyz hunter2-very-secret")
    assert "pa55word" not in s and "abc123" not in s and "xyz" not in s and "hunter2" not in s


def test_custom_patterns_and_sql_literals():
    r = Redactor(patterns=[{"pattern": r"acme_\w+", "replacement": "tenant_x"}], sql_literals=True)
    assert r.sql("SELECT * FROM acme_orders WHERE email = 'bob@acme.com'") == "SELECT * FROM tenant_x WHERE email = '…'"


def test_tree_redacts_nested():
    r = Redactor(secrets=["s3cr3tvalue"])
    assert r.tree({"a": ["x s3cr3tvalue"], "sql": "SELECT 's3cr3tvalue'"}) == {"a": ["x [secret]"], "sql": "SELECT '[secret]'"}


DUMP = r"""
--
-- PostgreSQL database dump
--
\restrict abc
SET statement_timeout = 0;
SELECT pg_catalog.set_config('search_path', '', false);
CREATE ROLE app LOGIN PASSWORD 'topsecret';
CREATE TABLE public.acme_customers (id bigint NOT NULL, email text);
ALTER TABLE public.acme_customers OWNER TO app;
COMMENT ON TABLE public.acme_customers IS 'owned by Jane Doe, ticket OPS-42';
COPY public.acme_customers (id, email) FROM stdin;
1	jane@acme.example
2	bob@acme.example
\.
INSERT INTO public.acme_customers VALUES (3, 'x@acme.example');
CREATE INDEX acme_customers_email ON public.acme_customers (email);
GRANT SELECT ON public.acme_customers TO reporting;
CREATE SUBSCRIPTION s CONNECTION 'host=prod password=pw' PUBLICATION p;
"""


def test_import_schema_strips_data_and_secrets():
    res = import_schema(DUMP, rename={"acme_customers": "customers"})
    out = res.sql
    for bad in ("topsecret", "Jane", "jane@", "bob@", "x@acme", "OWNER", "GRANT", "SUBSCRIPTION", "password", "public.acme_customers", "\\restrict"):
        assert bad not in out, bad
    assert "CREATE TABLE public.customers" in out and "CREATE INDEX" in out
    assert res.copy_rows_dropped == 2
    assert res.removed["data rows (INSERT)"] == 1


def test_import_mask_literals():
    res = import_schema("CREATE TABLE t (s text DEFAULT 'internal-host-7');", mask_literals=True)
    assert "internal-host" not in res.sql
