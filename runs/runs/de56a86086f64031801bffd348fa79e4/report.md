# Loom session report

- session: `de56a86086f64031801bffd348fa79e4`
- pipeline: rnaseq-de-rice
- run_id: `de56a86086f64031801bffd348fa79e4-20261007T123424-ecbfbe0f`
- generated: 2026-10-07T09:34:25+00:00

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

- `ro_crate`: `runs/de56a86086f64031801bffd348fa79e4/ro-crate-metadata.json`

## Thresholds (pipeline.yaml, §6.1)

- `overlap_de_genes`: 0.8
