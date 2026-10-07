# Loom session report

- session: `sess-sel-verdict`
- pipeline: rnaseq-de-rice
- run_id: `sess-sel-verdict-20261007T143911-871dd1ad`
- generated: 2026-10-07T11:39:11+00:00

## Verdict

**reproduced** — Thresholds met; interventions did not lower the verdict.

## Metrics vs thresholds

| metric | value | threshold | met |
|---|---|---|---|
| overlap_de_genes | 1 | 0.8 | yes |

## Interventions

_No self-healing interventions were applied._

## Cost

- `Anthropic`: 3100 in / 54 out tokens (5 calls)
- total cost: $0.0095
- compute time: 0.0 s

## Artifacts

- `ro_crate`: `runs/sess-sel-verdict/ro-crate-metadata.json`

## Thresholds (pipeline.yaml, §6.1)

- `overlap_de_genes`: 0.8
