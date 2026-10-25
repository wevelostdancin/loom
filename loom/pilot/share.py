"""Read-only share links: signed bearer tokens with an expiry.

The token is returned once and only its SHA-256 is stored. A link never grants
API access: it unlocks one rendered report page (and its Markdown), nothing
else, and it expires.
"""

from __future__ import annotations

import hashlib
import html
import json
import secrets
from datetime import UTC, datetime, timedelta

__all__ = [
    "expiry_iso",
    "hash_token",
    "new_token",
    "render_share_page",
]


def new_token() -> str:
    """An unguessable URL-safe token."""
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    """Stable hash stored in the database instead of the token itself."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def expiry_iso(days: int) -> str:
    """ISO expiry stamp for a link lifetime in days."""
    return (datetime.now(UTC) + timedelta(days=days)).isoformat()


def _verdict_block(verdict: dict | None) -> str:
    if not verdict:
        return "<p class='muted'>No verdict was computed for this run.</p>"
    value = html.escape(str(verdict.get("verdict") or "n/a"))
    thresholds = verdict.get("thresholds")
    if isinstance(thresholds, str):
        try:
            thresholds = json.loads(thresholds)
        except json.JSONDecodeError:
            thresholds = None
    detail = ""
    if isinstance(thresholds, dict) and thresholds:
        rows = "".join(
            f"<tr><td>{html.escape(str(name))}</td><td>{html.escape(str(value))}</td></tr>"
            for name, value in sorted(thresholds.items())
        )
        detail = f"<table><thead><tr><th>threshold</th><th>value</th></tr></thead><tbody>{rows}</tbody></table>"
    return f"<p class='verdict'>{value}</p>{detail}"


def render_share_page(
    session: dict,
    report: str | None,
    verdict: dict | None,
    *,
    expires_at: str,
) -> str:
    """Render the read-only HTML page for one shared run.

    All run-supplied strings are escaped; the Markdown report is shown in a
    pre block rather than interpreted, so a report cannot inject HTML.
    """
    mode = str(session.get("mode") or "explore")
    mode_label = (
        "Authoritative reproduction"
        if mode == "reproduce"
        else "Exploratory run — no reproducibility verdict"
    )
    title = html.escape(str(session.get("task_text") or session.get("session_id") or "Loom run"))
    body = html.escape(report) if report else "The report has not been generated yet."
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="robots" content="noindex,nofollow">
  <title>{title} — Loom</title>
  <style>
    :root {{ color-scheme: light dark; }}
    body {{ font: 15px/1.6 ui-sans-serif, system-ui, sans-serif; margin: 0; background: #f7f7f5; color: #1d1f1e; }}
    main {{ max-width: 900px; margin: 0 auto; padding: 40px 24px 80px; }}
    header {{ border-bottom: 1px solid #d9d9d4; padding-bottom: 18px; margin-bottom: 24px; }}
    h1 {{ font-size: 22px; margin: 0 0 8px; }}
    .mode {{ display: inline-block; padding: 3px 10px; border-radius: 999px; background: #e6efe9; font-size: 13px; }}
    .mode.explore {{ background: #f3ead9; }}
    .muted {{ color: #6b6f6c; }}
    pre {{ white-space: pre-wrap; word-break: break-word; background: #fff; border: 1px solid #d9d9d4; border-radius: 8px; padding: 18px; }}
    table {{ border-collapse: collapse; margin: 12px 0 24px; }}
    th, td {{ border-bottom: 1px solid #d9d9d4; padding: 6px 12px; text-align: left; }}
    .verdict {{ font-weight: 600; font-size: 17px; }}
    footer {{ margin-top: 40px; color: #6b6f6c; font-size: 13px; }}
  </style>
</head>
<body>
<main>
  <header>
    <h1>{title}</h1>
    <span class="mode {html.escape(mode)}">{html.escape(mode_label)}</span>
    <p class="muted">session {html.escape(str(session.get("session_id") or ""))} · read-only · link expires {html.escape(expires_at)}</p>
  </header>
  <section>
    <h2>Verdict</h2>
    {_verdict_block(verdict)}
  </section>
  <section>
    <h2>Report</h2>
    <pre>{body}</pre>
  </section>
  <footer>Shared from a Loom pilot deployment. This page is read-only and contains no API access.</footer>
</main>
</body>
</html>
"""
