"""Redaction for everything Lockdrill writes (reports, logs, command output).

Built in, always on:
* the disposable server's generated password and any password in a DSN;
* ``password=``/``secret``/``token`` style key-value pairs;
* values of environment variables whose names look secret (PASSWORD, SECRET, TOKEN, KEY).

Configurable: extra regular expressions (``redaction.patterns``) and
``redaction.sql_literals``, which replaces string literals in SQL shown in
reports with ``'…'``.
"""

from __future__ import annotations

import os
import re

DSN_PW = re.compile(r"(postgres(?:ql)?://[^:/@\s]+:)([^@\s]+)(@)", re.I)
KV_PW = re.compile(r"\b(password|passwd|pwd|secret|token|api[_-]?key)(\s*[=:]\s*)('[^']*'|\"[^\"]*\"|\S+)", re.I)
SQL_LITERAL = re.compile(r"(?<![A-Za-z0-9_])'(?:[^']|'')*'")
SECRET_ENV = re.compile(r"(PASSWORD|SECRET|TOKEN|API_?KEY|PRIVATE)", re.I)


class Redactor:
    def __init__(self, secrets: list[str] | None = None, patterns: list[dict] | None = None, sql_literals: bool = False):
        vals = [s for s in (secrets or []) if s and len(s) >= 4]
        for k, v in os.environ.items():
            if SECRET_ENV.search(k) and v and len(v) >= 6:
                vals.append(v)
        self.secrets = sorted(set(vals), key=len, reverse=True)
        self.patterns = [(re.compile(p["pattern"]), p.get("replacement", "[redacted]")) for p in (patterns or [])]
        self.sql_literals = sql_literals

    def add_secret(self, value: str | None) -> None:
        if value and len(value) >= 4 and value not in self.secrets:
            self.secrets.append(value)
            self.secrets.sort(key=len, reverse=True)

    def text(self, s: str | None) -> str | None:
        if s is None:
            return None
        for v in self.secrets:
            s = s.replace(v, "[secret]")
        s = DSN_PW.sub(r"\1[secret]\3", s)
        s = KV_PW.sub(r"\1\2[secret]", s)
        for rx, rep in self.patterns:
            s = rx.sub(rep, s)
        return s

    def sql(self, s: str | None) -> str | None:
        if s is None:
            return None
        if self.sql_literals:
            s = SQL_LITERAL.sub("'…'", s)
        return self.text(s)

    def tree(self, obj, sql_keys=("sql", "query")):
        """Redact every string in a JSON-like structure."""
        if isinstance(obj, dict):
            return {k: (self.sql(v) if k in sql_keys and isinstance(v, str) else self.tree(v, sql_keys)) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self.tree(v, sql_keys) for v in obj]
        if isinstance(obj, str):
            return self.text(obj)
        return obj
