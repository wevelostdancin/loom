"""Prompt templates for the staged graph nodes (tech-spec §2.3).

Short building blocks for the ``plan`` / ``prepare_params`` / ``interpret``
stages (used from T0.7+): each template is formatted with the task context
and appended to the conversation as a user instruction.
"""

PLAN_TEMPLATE = """Break the task below into a concrete execution plan.

Pipeline: {pipeline_name} (version {pipeline_version})

Task:
{task}

Respond with STRICT JSON only — no markdown, no code fences, no extra text:
{{"steps": [{{"name": "<step description>", "tool": "<pipeline or tool name>", "params": {{}}}}], "rationale": "<one short sentence>"}}

- "steps" is the ordered list of steps; "tool" names the pipeline or tool the
  step uses; "params" lists the inputs/parameters the step needs.
- "rationale" explains in one short sentence why this plan fits the task.
"""

PARAMS_TEMPLATE = """Prepare the parameters for the selected pipeline.

Pipeline: {pipeline_name}

Available parameters (from the registry):
{parameter_descriptions}

Task and data context:
{task_context}

Return the parameters as a JSON object. Use only the parameters listed above;
ask instead of guessing when a required value is missing from the context.
"""

INTERPRET_TEMPLATE = """Interpret the results of the pipeline run and answer the original task.

Original task:
{task}

Pipeline: {pipeline_name}

Results summary:
{results_summary}

Respond with STRICT JSON only — no markdown, no code fences, no extra text:
{{"verdict_hint": "<short verdict, e.g. reproduced | not_reproduced | uncertain>", "key_findings": ["<finding>", "..."], "caveats": ["<limitation>", "..."]}}

- "key_findings" states the biological/agronomic results that answer the task.
- "caveats" states the limitations of the analysis.
"""
