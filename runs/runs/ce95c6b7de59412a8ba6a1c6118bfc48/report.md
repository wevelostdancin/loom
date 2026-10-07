# Loom session report

- session: `ce95c6b7de59412a8ba6a1c6118bfc48`
- pipeline: rnaseq-de-rice
- run_id: `ce95c6b7de59412a8ba6a1c6118bfc48-20261007T125212-e2460550`
- generated: 2026-10-07T09:52:12+00:00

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

- `ro_crate`: `runs/ce95c6b7de59412a8ba6a1c6118bfc48/ro-crate-metadata.json`

## Thresholds (pipeline.yaml, §6.1)

- `overlap_de_genes`: 0.8
