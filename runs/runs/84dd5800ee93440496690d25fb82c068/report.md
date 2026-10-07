# Loom session report

- session: `84dd5800ee93440496690d25fb82c068`
- pipeline: rnaseq-de-rice
- run_id: `84dd5800ee93440496690d25fb82c068-20261007T130724-96215f0a`
- generated: 2026-10-07T10:07:25+00:00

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

- `ro_crate`: `runs/84dd5800ee93440496690d25fb82c068/ro-crate-metadata.json`

## Thresholds (pipeline.yaml, §6.1)

- `overlap_de_genes`: 0.8
