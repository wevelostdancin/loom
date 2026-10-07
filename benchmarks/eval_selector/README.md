# eval_selector — offline selector accuracy benchmark (T13, WP9)

Measures top-1 accuracy of the OFFLINE selector path:
[`build_candidates()`](../../loom/selector/fallback.py) — the keyword ranking
that [`select_pipeline()`](../../loom/selector/classifier.py) returns as its
top-3 `candidates` on low confidence. No LLM, no network.

## Layout

- `run_eval.py` — the eval harness and accuracy gate (exit 1 below 0.8).
- `cases/*.yaml` — one case per file, 24 cases (12 RNA-seq differential
  expression → `rnaseq-de-rice`, 12 16S soil amplicon metagenomics →
  `ampliseq-16s-soil`), matching the two pipelines in `pipelines/`.

## Case format

```yaml
task: "Run differential expression analysis on my rice RNA-seq counts matrix."
expected_pipeline: rnaseq-de-rice
```

`expected_pipeline` is what the offline selector can actually achieve — the
cases were verified locally (accuracy 24/24 = 1.000, threshold 0.8).

## Run

```sh
.venv/bin/python benchmarks/eval_selector/run_eval.py
```

The gate is also exercised by `tests/test_eval_selector.py` and by the CI
workflow `ci/regression.yml` on PRs touching `loom/core/`, `loom/selector/`
or `loom/core/prompts/`.