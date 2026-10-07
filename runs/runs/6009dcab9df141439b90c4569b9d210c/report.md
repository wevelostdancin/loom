# Loom session report

- session: `6009dcab9df141439b90c4569b9d210c`
- pipeline: rnaseq-de-rice
- run_id: `6009dcab9df141439b90c4569b9d210c-20261007T114054-50b35f08`
- generated: 2026-10-07T08:40:54+00:00

## Verdict

**reproduced** — Thresholds met; interventions did not lower the verdict.

## Metrics vs thresholds

| metric | value | threshold | met |
|---|---|---|---|
| overlap_de_genes | 1 | 0.8 | yes |

## Interventions

_No self-healing interventions were applied._

## Cost

- `Anthropic`: 1104 in / 6 out tokens (1 calls)
- total cost: $0.0033
- compute time: 0.0 s

## Artifacts

- `ro_crate`: `runs/6009dcab9df141439b90c4569b9d210c/ro-crate-metadata.json`

## Thresholds (pipeline.yaml, §6.1)

- `overlap_de_genes`: 0.8
