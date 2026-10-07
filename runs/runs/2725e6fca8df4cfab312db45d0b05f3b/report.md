# Loom session report

- session: `2725e6fca8df4cfab312db45d0b05f3b`
- pipeline: rnaseq-de-rice
- run_id: `2725e6fca8df4cfab312db45d0b05f3b-20261007T141828-e7939dea`
- generated: 2026-10-07T11:18:29+00:00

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

- `ro_crate`: `runs/2725e6fca8df4cfab312db45d0b05f3b/ro-crate-metadata.json`

## Thresholds (pipeline.yaml, §6.1)

- `overlap_de_genes`: 0.8
