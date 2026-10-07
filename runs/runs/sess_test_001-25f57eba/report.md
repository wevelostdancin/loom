# Loom session report

- session: `sess_test_001-25f57eba`
- pipeline: rnaseq-de-rice
- run_id: `sess_test_001-25f57eba-20261007T143128-07e2400d`
- generated: 2026-10-07T11:31:29+00:00

## Verdict

**not_reproduced_unexplained** — Thresholds not met; no explanation found — diagnostic report is v1.0 (§12).

## Metrics vs thresholds

| metric | value | threshold | met |
|---|---|---|---|
| overlap_de_genes | n/a | 0.8 | no |
| log2fc_correlation | n/a | 0.9 | no |

## Interventions

_No self-healing interventions were applied._

## Cost

- `Anthropic`: 1614 in / 15 out tokens (3 calls)
- total cost: $0.0049
- compute time: 0.0 s

## Artifacts

- `ro_crate`: `runs/sess_test_001-25f57eba/ro-crate-metadata.json`

## Thresholds (pipeline.yaml, §6.1)

- `log2fc_correlation`: 0.9
- `overlap_de_genes`: 0.8
