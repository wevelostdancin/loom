"""Prompt templates of the agent loop.

The staged Biomni graph (its <execute>/<solution> system prompt and the
plan/params/interpret templates) was removed together with the graph itself:
the agent loop drives tools through JSON schemas, so a prompt that speaks in
tags would only teach the model a protocol nothing parses. The bounded
design/interpretation prompts went with the one-shot assistant tools that used
them; what the loop needs is assembled in loom.server.runner_service.
"""
