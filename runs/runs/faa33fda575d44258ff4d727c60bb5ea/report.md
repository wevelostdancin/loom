# Loom session report

- session: `faa33fda575d44258ff4d727c60bb5ea`
- pipeline: rnaseq-de-rice
- run_id: `faa33fda575d44258ff4d727c60bb5ea-20261007T140502-62ee836e`
- generated: 2026-10-07T11:05:02+00:00

## Verdict

**reproduced** — Thresholds met; interventions did not lower the verdict.

## Metrics vs thresholds

| metric | value | threshold | met |
|---|---|---|---|
| overlap_de_genes | 1 | 0.8 | yes |

## Interventions

_No self-healing interventions were applied._

## Cost

- `Anthropic`: 1221 in / 6 out tokens (1 calls)
- total cost: $0.0037
- compute time: 0.0 s

## Artifacts

- `ro_crate`: `runs/faa33fda575d44258ff4d727c60bb5ea/ro-crate-metadata.json`

## Thresholds (pipeline.yaml, §6.1)

- `overlap_de_genes`: 0.8
