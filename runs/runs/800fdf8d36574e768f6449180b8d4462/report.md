# Loom session report

- session: `800fdf8d36574e768f6449180b8d4462`
- pipeline: rnaseq-de-rice
- run_id: `800fdf8d36574e768f6449180b8d4462-20261007T112006-40dd51d5`
- generated: 2026-10-07T08:20:07+00:00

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

- `ro_crate`: `runs/800fdf8d36574e768f6449180b8d4462/ro-crate-metadata.json`

## Thresholds (pipeline.yaml, §6.1)

- `overlap_de_genes`: 0.8
