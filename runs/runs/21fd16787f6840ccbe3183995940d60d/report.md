# Loom session report

- session: `21fd16787f6840ccbe3183995940d60d`
- pipeline: rnaseq-de-rice
- run_id: `21fd16787f6840ccbe3183995940d60d-20261007T120414-2195c5c9`
- generated: 2026-10-07T09:04:15+00:00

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

- `ro_crate`: `runs/21fd16787f6840ccbe3183995940d60d/ro-crate-metadata.json`

## Thresholds (pipeline.yaml, §6.1)

- `overlap_de_genes`: 0.8
