"""Loom web UI (WP8, plan §2 WP8): Gradio demo over the HTTP API only.

Modules:
    ui_logic: pure UI logic (SSE parsing, HITL cards, verdict/batch
        formatting) — no gradio, no I/O, tested without gradio.
    api_client: thin httpx client for ``loom/server/api.py`` — no gradio.
    gradio_demo: the Gradio application itself (requires ``loom[web]``).
"""
