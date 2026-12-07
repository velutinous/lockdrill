"""Self-contained HTML timeline/report viewer (no external requests; strict CSP)."""

from __future__ import annotations

import json
from importlib import resources


def render_html(report: dict) -> str:
    template = resources.files("lockdrill.report").joinpath("viewer.html").read_text(encoding="utf-8")
    payload = json.dumps(report, default=str)
    # Make the JSON safe inside <script>: no "</" sequences, no HTML comment openers.
    payload = payload.replace("<", "\\u003c").replace(">", "\\u003e").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    title = f"Lockdrill: {report.get('lab', '')} ({report.get('analysis', {}).get('verdict', '')})"
    title = title.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return template.replace("/*__REPORT__*/", payload, 1).replace("<title>Lockdrill report</title>", f"<title>{title}</title>", 1)
