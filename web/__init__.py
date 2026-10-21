"""Loom web UI (WP8, plan §2 WP8): Gradio demo over the HTTP API only.

Modules:
    ui: pure UI logic as a package (``ui.sse``, ``ui.render``,
        ``ui.graph_model``) — no gradio, no I/O, tested without gradio.
        ``ui_logic`` stays importable as a back-compat facade.
    api_client: thin httpx client for ``loom/server/api.py`` — no gradio.
    graph_view: plotly figure builder over the pure graph model.
    gradio_demo: the Gradio application itself (requires ``loom[web]``).
"""
