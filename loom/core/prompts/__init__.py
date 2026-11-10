"""Prompt templates that are still part of the agent.

The staged Biomni graph (its <execute>/<solution> system prompt and the
plan/params/interpret templates) was removed together with the graph itself:
the agent loop drives tools through JSON schemas, so a prompt that speaks in
tags would only teach the model a protocol nothing parses. What remains here is
loom.core.prompts.assistant — the bounded design/interpretation prompts the
agent's own tools call.
"""
