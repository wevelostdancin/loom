# Loom session report

- session: `25a0f634f23a425e9fd4d0ea04fa4668`
- pipeline: rnaseq-de-rice
- run_id: `25a0f634f23a425e9fd4d0ea04fa4668-20261007T132800-62b8b7f1`
- generated: 2026-10-07T10:28:01+00:00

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

- `ro_crate`: `runs/25a0f634f23a425e9fd4d0ea04fa4668/ro-crate-metadata.json`

## Thresholds (pipeline.yaml, §6.1)

- `overlap_de_genes`: 0.8
