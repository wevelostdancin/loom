# Loom session report

- session: `65eb9eec07d7443b96891fc86bb8e526`
- pipeline: rnaseq-de-rice
- run_id: `65eb9eec07d7443b96891fc86bb8e526-20261007T143207-cc6d5d91`
- generated: 2026-10-07T11:32:07+00:00

## Verdict

**reproduced** — Thresholds met; interventions did not lower the verdict.

## Metrics vs thresholds

| metric | value | threshold | met |
|---|---|---|---|
| overlap_de_genes | 1 | 0.8 | yes |

## Interventions

_No self-healing interventions were applied._

## Cost

- `Anthropic`: 1554 in / 18 out tokens (3 calls)
- total cost: $0.0047
- compute time: 0.0 s

## Artifacts

- `ro_crate`: `runs/65eb9eec07d7443b96891fc86bb8e526/ro-crate-metadata.json`

## Thresholds (pipeline.yaml, §6.1)

- `overlap_de_genes`: 0.8
