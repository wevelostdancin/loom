# Roadmap notes

## Notifications — removed (token-economy plan, Phase 6.2)

`loom/notifications/` was deleted on 2026-10-07. It was an empty package
placeholder for WP10 ("webhook notification", tech-spec §13.3) and never
contained any code; batch sessions that park in `waiting_hitl` simply stay
there until a human resumes them (see `loom/queue/worker.py`).

**Where notifications may return:** only when a real delivery channel exists
(e.g. a concrete webhook/Slack/Telegram integration with a configured
endpoint). Until then, do not re-create the package — the resume path is the
server API (`loom/server/api.py`), and any future notification layer should
hook into the terminal-status transitions of `SessionRunnerService`
(`loom/server/runner_service.py`) rather than the queue worker.

**Rule of thumb (token-economy plan):** implement notifications only when a
real channel exists — no speculative scaffolding.