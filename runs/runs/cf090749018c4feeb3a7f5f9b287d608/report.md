# Loom session report

- session: `cf090749018c4feeb3a7f5f9b287d608`
- pipeline: rnaseq-de-rice
- run_id: `cf090749018c4feeb3a7f5f9b287d608-20261007T113213-1d1fa16b`
- generated: 2026-10-07T08:32:13+00:00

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

- `ro_crate`: `runs/cf090749018c4feeb3a7f5f9b287d608/ro-crate-metadata.json`

## Thresholds (pipeline.yaml, §6.1)

- `overlap_de_genes`: 0.8
