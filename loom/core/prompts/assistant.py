"""Prompt templates for on-demand assistant actions.

Both actions return STRICT JSON; the server renders it, never the LLM.
"""

EXPERIMENT_DESIGN_TEMPLATE = """Design an experiment for the task below.

Task:
{task}

Selected pipeline (if any):
{pipeline_context}

Data context:
{data_context}

Registry parameters (if known):
{parameter_context}

Respond with STRICT JSON only — no markdown, no code fences, no extra text:
{{"summary": "<2-3 sentence design summary>",
  "hypothesis": "<testable hypothesis>",
  "design_type": "<e.g. controlled comparison, time course, factorial>",
  "groups": [{{"name": "<group>", "role": "<control|treatment|...>", "n": <integer>, "notes": "<optional>"}}],
  "contrasts": ["<contrast>"],
  "controls": ["<control and why>"],
  "sample_size_rationale": "<power/precision reasoning, or explicitly unknown>",
  "sequencing_depth": "<recommended depth and why, or unknown>",
  "randomization": "<randomization/b blocking advice>",
  "confounders": ["<confounder and mitigation>"],
  "pipeline": "<pipeline name or null>",
  "parameters": {{"<param>": "<suggestion>"}},
  "risks": ["<risk>"],
  "caveats": ["<limitation>"]}}

Rules:
- Never invent a sample size or effect size without saying it is an assumption.
- Distinguish biological replicates from technical replicates.
- If the task lacks information, state exactly what is missing in caveats.
- Keep the design executable by the selected Loom pipeline; do not propose tools
  that are not in the registry.
"""

BIOLOGICAL_INTERPRETATION_TEMPLATE = """Interpret the biological meaning of the completed analysis.

Original task:
{task}

Pipeline: {pipeline_name}

Verdict and metrics:
{verdict_context}

Produced outputs / report:
{results_context}

Operator question (optional):
{question}

Respond with STRICT JSON only — no markdown, no code fences, no extra text:
{{"summary": "<2-4 sentence biological interpretation>",
  "key_findings": [{{"finding": "<finding>", "evidence": "<metric/output evidence>", "confidence": "<high|medium|low>"}}],
  "biological_mechanisms": ["<plausible mechanism, explicitly labelled as hypothesis>"],
  "pathways": ["<pathway/process, only if supported by the data>"],
  "caveats": ["<limitation>"],
  "next_experiments": ["<validation experiment>"]}}

Rules:
- Separate observations (what the data show) from hypotheses (what they may mean).
- Do not claim pathway enrichment unless the outputs contain enrichment data;
  say "not measured" instead.
- If the verdict is not reproducible or exploratory, say what cannot be concluded.
- Cite the produced metric names/values when possible.
"""
