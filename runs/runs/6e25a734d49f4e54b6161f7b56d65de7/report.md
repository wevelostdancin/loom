# Loom session report

- session: `6e25a734d49f4e54b6161f7b56d65de7`
- pipeline: rnaseq-de-rice
- run_id: `6e25a734d49f4e54b6161f7b56d65de7-20261007T125942-8ef37d0d`
- generated: 2026-10-07T09:59:43+00:00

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

- `ro_crate`: `runs/6e25a734d49f4e54b6161f7b56d65de7/ro-crate-metadata.json`

## Thresholds (pipeline.yaml, §6.1)

- `overlap_de_genes`: 0.8
