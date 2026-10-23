# Reproducing a published paper

Loom answers one question about a paper: **given the authors' pipeline, inputs and
reference, does our run reproduce the result they reported?** Not "does the pipeline
run" — that is a smoke test — but "is the published claim reproducible here, with
evidence".

The answer is a *verdict* computed from the article's own numbers, plus an
RO-Crate that records exactly what ran.

## What you need from the paper

| # | Artefact | Where it lands |
|---|---|---|
| 1 | Nextflow pipeline + pinned revision (or a `main.nf`) | `pipelines/<name>/pipeline.yaml` → `nextflow:` |
| 2 | Parameters actually used in the paper | same file → `parameters:`, or `analysis.parameters` with `passthrough_params: true` |
| 3 | Reference + assembly + release | `references/registry.yaml` (pinned `sha256`) |
| 4 | Input data (FASTQ / counts / samplesheet) | `papers/<slug>/data/…` + `analysis.inputs` |
| 5 | The reported result, machine-readable (DE gene list, log2FC table, genus list) | `papers/<slug>/expected/…` + `analysis.expected_results` |
| 6 | Thresholds the paper's claim depends on | `pipelines/<name>/pipeline.yaml` → `thresholds:` |

If #5 is missing (a figure, a PDF table only) the pre-flight **refuses to run**
(exit 2): a reproduction that cannot be judged is not a reproduction. Use
`smoke: true` when you only want to prove the execution path.

## Step 1 — describe the pipeline

A paper usually ships a command like:

```bash
nextflow run nf-core/rnaseq -r 3.14.0 -profile docker \
  --input samplesheet.csv --fasta genome.fa --gtf genes.gtf \
  --outdir results --aligner star_salmon
```

That maps to `pipelines/rnaseq-de-rice/pipeline.yaml`:

```yaml
nextflow:
  pipeline: nf-core/rnaseq
  revision: "3.14.0"          # the paper's exact tag, never `master`
passthrough_params: true      # forward the paper's nf-core flags verbatim
parameters:
  - name: contrast
    type: str
    required: true
```

`passthrough_params: true` is what makes a paper reproducible without modelling
every nf-core flag in the schema; declared parameters keep their type/range
validation either way.

## Step 2 — pin the reference

The registry refuses to run against an unverified reference. For a directory:

```bash
loom references --hash /data/refs/IRGSP-1.0
# → 9f2c…  (paste into references/registry.yaml as sha256)
```

```yaml
- organism: Oryza_sativa
  assembly: IRGSP-1.0
  source: Ensembl Plants
  source_release: "59"
  annotation_quality: high
  sha256: 9f2c…                      # real hash, not PLACEHOLDER
  locator: /data/refs/IRGSP-1.0      # local dir, or http(s)://archive.tar.gz
  params:                            # → Nextflow params (absolute paths)
    fasta: genome.fa
    gtf: annotation.gtf
```

`loom references --verify` checks every entry: pinned hash, locator present
(and, for local paths, existing), `params` inside the root, no duplicate
identity. An archive under `locator` is downloaded, hash-checked and extracted
into the cache (`LOOM_REFERENCE_CACHE`, default `./.loom-references`, gitignored).
On every later run the extracted tree is compared against a fingerprint recorded
at extraction time: a modified cache directory is refused, never served.

## Step 3 — write the paper manifest

Copy `papers/_template/` and fill it in:

```yaml
schema_version: 1
paper:
  title: "…"
  doi: "10.…"                     # what makes the verdict traceable
analysis:
  pipeline: rnaseq-de-rice
  session: paper-<slug>
  inputs:
    samplesheet: data/samplesheet.csv   # relative to this file
  reference: {organism: Oryza_sativa, assembly: IRGSP-1.0, …}
  parameters: {contrast: stress_vs_control}
  expected_results:
    de_genes: expected/de_genes.txt     # one gene per line
    log2fc: expected/log2fc.tsv         # gene<TAB>log2FC
    metrics: {overlap_de_genes: 0.8}    # optional override of pipeline thresholds
```

A paper threshold must be in `(0, 1]`: a bar at `0` would let a manifest lower
the standard it is judged against. Overrides are shown in the pre-flight
checklist (`paper thresholds: …`) and in `report.md` with their source
(`paper` vs `pipeline`).

Expected-results formats: `.txt` (one label per line), `.tsv`/`.csv` (header or
not; label column `gene`/`gene_id`/`taxon`/`label`, value column
`log2fc`/`log2FC`/`log2_fold_change`). `#` comments and blank lines are ignored.

## Step 4 — pre-flight (no compute spent)

```bash
loom reproduce papers/<slug>/paper.yaml --dry-run
```

```
paper:    A published rice drought study
pipeline: rnaseq-de-rice (nf-core/rnaseq @ 3.14.0)
checks:
  OK   pipeline: 'rnaseq-de-rice' found in pipelines
  OK   parameters: 1 parameter(s) accepted (passthrough)
  OK   inputs: 1 input(s) exist
  OK   reference: Oryza_sativa/IRGSP-1.0 pinned (sha256 9f2c…, locator /data/refs/IRGSP-1.0)
  OK   expected_results: files present: de_genes, log2fc
  OK   nfcore_params: input parameter provided
dry run: manifest is runnable
```

Exit codes: `0` ready, `2` not ready (a `FAIL` row names the fix). Inputs are
checked for existence, samplesheet columns, sample-id uniqueness, and FASTQ
pairing; expected-result files are **parsed**, not merely found; threshold
override keys and the session id (it becomes a directory name) are validated —
all before Nextflow is ever launched.

## Step 5 — run it

Smoke first, on the pipeline's own tiny dataset (proves the infrastructure, not
the science):

```bash
LOOM_NEXTFLOW_PROFILE=test,docker loom reproduce papers/nfcore-rnaseq-smoke/paper.yaml
```

Then the real thing, with the paper's own data and profile:

```bash
loom reproduce papers/<slug>/paper.yaml --profile docker --timeout 86400
```

Containers: `daemon` + Docker CLI. In Docker deployment use the overlay, which
mounts the socket and keeps host/container paths identical (Nextflow asks the
daemon to bind-mount absolute paths):

```bash
docker compose -f docker-compose.yml -f docker-compose.reproduce.yml up -d worker
```

## What the verdict means

Metrics are computed only when their data exists; a metric with no data counts
as **not met**, never as passed.

| Metric | Needs | Threshold key |
|---|---|---|
| `overlap_de_genes` | DE gene sets (paper vs run) | `overlap_de_genes` |
| `log2fc_correlation` | gene → log2FC on both sides, ≥2 common genes | `log2fc_correlation` |
| `overlap_taxa_genus` | genus sets (16S) | `overlap_taxa_genus` |

| Verdict | Meaning |
|---|---|
| `reproduced` | every metric met, no interventions |
| `reproduced_with_interventions` | met, but a parametric change was applied (logged) |
| `requires_human_confirmation` | a structural change was applied — a human must judge |
| `not_reproduced_explained` | metrics missed, and the interpretation explains why |
| `not_reproduced_unexplained` | metrics missed, no explanation — the interesting case |

Exit code: `0` for the two reproduced verdicts, `1` otherwise.

## Outputs

Inside `papers/<slug>/runs/<session>/<UTC timestamp>-<random>/` — a fresh
directory per invocation (two runs in the same second included), so a failed
retry cannot leave the previous run's `report.md` (with its old "reproduced")
next to new evidence. `--work-dir` is a **parent** for that directory, and
`--out-dir` is cleared of the previous run's `report.md`/`reproduction.json`
before artifacts are written:

| File | Content |
|---|---|
| `report.md` | citation, verdict, metrics vs thresholds, provenance |
| `reproduction.json` | machine-readable summary: paper, pipeline, reference hash, params, verdict, metrics |
| `ro-crate-metadata.json` | RO-Crate 1.1 with pipeline/params/reference/output hashes |
| `work/` | Nextflow work dir, `params.yaml`, `trace.txt`, `runner.log` |

## Honest limits

- The verdict is metric-based, not a re-read of the paper's Discussion. It
  proves the *numbers* line up at the declared thresholds; it does not prove the
  biology.
- Ground truth must come from the article (supplementary tables). Extracting it
  is human work — the platform cannot parse a PDF figure.
- If the paper's pipeline is not nf-core, write a `pipeline.yaml` whose
  `nextflow.pipeline` points at the authors' repo and revision; the same
  machinery applies.
- `smoke: true` runs skip the reference and the verdict by design; they prove
  only that the execution path works — and their exit 0 does not mean
  "reproduced".
- `analysis.session` must match `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`: it names the
  run directory, and path traversal must not be expressible in a manifest.

## Can this machine run it?

`--dry-run` judges the manifest; it cannot see that the machine has no
Nextflow, no Docker daemon, or a reference cache it may not write:

```bash
loom doctor            # human-readable, exit 1 on a hard blocker
loom doctor --json     # for CI / dashboards
```

| Check | `fail` means |
| --- | --- |
| `python` | interpreter older than 3.11 |
| `nextflow` | binary missing or launcher broken (no Java) |
| `java` | not on PATH — a warning: `NXF_JAVA_HOME` may still work |
| `docker` | the profile needs Docker and either the client or the daemon is missing |
| `references` | a registry entry is a PLACEHOLDER, unlocated, or duplicated |
| `reference_cache` | the cache directory is not writable (`LOOM_REFERENCE_CACHE`) |
| `papers` | *warning*: no manifest passes today's pre-flight |

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `nextflow binary not found` | install Nextflow or set `LOOM_NEXTFLOW_PATH` |
| `docker: not found` | image without the CLI — use the current image or `LOOM_NEXTFLOW_PROFILE=conda` |
| Nextflow sees an empty work dir | host/container path mismatch — use `docker-compose.reproduce.yml` |
| `reference has no locator` | fill `locator:` in `references/registry.yaml` |
| `refusing to use an unpinned reference` | fill the real `sha256` (`loom references --hash <dir>`) |
| `unknown parameter` | declare it in `pipeline.yaml`, or set `passthrough_params: true` |
| verdict `not_reproduced_unexplained` | compare `report.md` metrics with the paper's thresholds; a real difference is a finding, not a bug |
## Preparing a real pipeline

A pipeline the registry does not know cannot be reproduced, so adding one is
the first step of filling the platform:

```bash
loom pipeline new nfcore-rnaseq-rice --analysis-type rnaseq_de --organism Oryza_sativa
loom validate pipelines/nfcore-rnaseq-rice/pipeline.yaml
```

The scaffold inherits the Nextflow pin, parameters, thresholds and expected
outputs of an existing manifest with the same analysis type (from `--dir`, or
from the repository's `pipelines/`), so the new file is valid from the first
second and only the paper-specific fields are left to fill in. Without a
template of that type it emits an explicitly marked minimal manifest. A pin
that is still a `TODO` placeholder is a blocking pre-flight failure — a
scaffold can never be launched by accident.

# Reproducing a published paper

Loom answers one question about a paper: **given the authors' pipeline, inputs and
reference, does our run reproduce the result they reported?** Not "does the pipeline
run" — that is a smoke test — but "is the published claim reproducible here, with
evidence".

The answer is a *verdict* computed from the article's own numbers, plus an
RO-Crate that records exactly what ran.

## What you need from the paper

| # | Artefact | Where it lands |
|---|---|---|
| 1 | Nextflow pipeline + pinned revision (or a `main.nf`) | `pipelines/<name>/pipeline.yaml` → `nextflow:` |
| 2 | Parameters actually used in the paper | same file → `parameters:`, or `analysis.parameters` with `passthrough_params: true` |
| 3 | Reference + assembly + release | `references/registry.yaml` (pinned `sha256`) |
| 4 | Input data (FASTQ / counts / samplesheet) | `papers/<slug>/data/…` + `analysis.inputs` |
| 5 | The reported result, machine-readable (DE gene list, log2FC table, genus list) | `papers/<slug>/expected/…` + `analysis.expected_results` |
| 6 | Thresholds the paper's claim depends on | `pipelines/<name>/pipeline.yaml` → `thresholds:` |

If #5 is missing (a figure, a PDF table only) the pre-flight **refuses to run**
(exit 2): a reproduction that cannot be judged is not a reproduction. Use
`smoke: true` when you only want to prove the execution path.

## Step 1 — describe the pipeline

A paper usually ships a command like:

```bash
nextflow run nf-core/rnaseq -r 3.14.0 -profile docker \
  --input samplesheet.csv --fasta genome.fa --gtf genes.gtf \
  --outdir results --aligner star_salmon
```

That maps to `pipelines/rnaseq-de-rice/pipeline.yaml`:

```yaml
nextflow:
  pipeline: nf-core/rnaseq
  revision: "3.14.0"          # the paper's exact tag, never `master`
passthrough_params: true      # forward the paper's nf-core flags verbatim
parameters:
  - name: contrast
    type: str
    required: true
```

`passthrough_params: true` is what makes a paper reproducible without modelling
every nf-core flag in the schema; declared parameters keep their type/range
validation either way.

## Step 2 — pin the reference

The registry refuses to run against an unverified reference. For a directory:

```bash
loom references --hash /data/refs/IRGSP-1.0
# → 9f2c…  (paste into references/registry.yaml as sha256)
```

```yaml
- organism: Oryza_sativa
  assembly: IRGSP-1.0
  source: Ensembl Plants
  source_release: "59"
  annotation_quality: high
  sha256: 9f2c…                      # real hash, not PLACEHOLDER
  locator: /data/refs/IRGSP-1.0      # local dir, or http(s)://archive.tar.gz
  params:                            # → Nextflow params (absolute paths)
    fasta: genome.fa
    gtf: annotation.gtf
```

`loom references --verify` checks every entry: pinned hash, locator present
(and, for local paths, existing), `params` inside the root, no duplicate
identity. An archive under `locator` is downloaded, hash-checked and extracted
into the cache (`LOOM_REFERENCE_CACHE`, default `./.loom-references`, gitignored).
On every later run the extracted tree is compared against a fingerprint recorded
at extraction time: a modified cache directory is refused, never served.

## Step 3 — write the paper manifest

Copy `papers/_template/` and fill it in:

```yaml
schema_version: 1
paper:
  title: "…"
  doi: "10.…"                     # what makes the verdict traceable
analysis:
  pipeline: rnaseq-de-rice
  session: paper-<slug>
  inputs:
    samplesheet: data/samplesheet.csv   # relative to this file
  reference: {organism: Oryza_sativa, assembly: IRGSP-1.0, …}
  parameters: {contrast: stress_vs_control}
  expected_results:
    de_genes: expected/de_genes.txt     # one gene per line
    log2fc: expected/log2fc.tsv         # gene<TAB>log2FC
    metrics: {overlap_de_genes: 0.8}    # optional override of pipeline thresholds
```

A paper threshold must be in `(0, 1]`: a bar at `0` would let a manifest lower
the standard it is judged against. Overrides are shown in the pre-flight
checklist (`paper thresholds: …`) and in `report.md` with their source
(`paper` vs `pipeline`).

Expected-results formats: `.txt` (one label per line), `.tsv`/`.csv` (header or
not; label column `gene`/`gene_id`/`taxon`/`label`, value column
`log2fc`/`log2FC`/`log2_fold_change`). `#` comments and blank lines are ignored.

## Step 4 — pre-flight (no compute spent)

```bash
loom reproduce papers/<slug>/paper.yaml --dry-run
```

```
paper:    A published rice drought study
pipeline: rnaseq-de-rice (nf-core/rnaseq @ 3.14.0)
checks:
  OK   pipeline: 'rnaseq-de-rice' found in pipelines
  OK   parameters: 1 parameter(s) accepted (passthrough)
  OK   inputs: 1 input(s) exist
  OK   reference: Oryza_sativa/IRGSP-1.0 pinned (sha256 9f2c…, locator /data/refs/IRGSP-1.0)
  OK   expected_results: files present: de_genes, log2fc
  OK   nfcore_params: input parameter provided
dry run: manifest is runnable
```

Exit codes: `0` ready, `2` not ready (a `FAIL` row names the fix). Inputs are
checked for existence, samplesheet columns, sample-id uniqueness, and FASTQ
pairing; expected-result files are **parsed**, not merely found; threshold
override keys and the session id (it becomes a directory name) are validated —
all before Nextflow is ever launched.

## Step 5 — run it

Smoke first, on the pipeline's own tiny dataset (proves the infrastructure, not
the science):

```bash
LOOM_NEXTFLOW_PROFILE=test,docker loom reproduce papers/nfcore-rnaseq-smoke/paper.yaml
```

Then the real thing, with the paper's own data and profile:

```bash
loom reproduce papers/<slug>/paper.yaml --profile docker --timeout 86400
```

Containers: `daemon` + Docker CLI. In Docker deployment use the overlay, which
mounts the socket and keeps host/container paths identical (Nextflow asks the
daemon to bind-mount absolute paths):

```bash
docker compose -f docker-compose.yml -f docker-compose.reproduce.yml up -d worker
```

## What the verdict means

Metrics are computed only when their data exists; a metric with no data counts
as **not met**, never as passed.

| Metric | Needs | Threshold key |
|---|---|---|
| `overlap_de_genes` | DE gene sets (paper vs run) | `overlap_de_genes` |
| `log2fc_correlation` | gene → log2FC on both sides, ≥2 common genes | `log2fc_correlation` |
| `overlap_taxa_genus` | genus sets (16S) | `overlap_taxa_genus` |

| Verdict | Meaning |
|---|---|
| `reproduced` | every metric met, no interventions |
| `reproduced_with_interventions` | met, but a parametric change was applied (logged) |
| `requires_human_confirmation` | a structural change was applied — a human must judge |
| `not_reproduced_explained` | metrics missed, and the interpretation explains why |
| `not_reproduced_unexplained` | metrics missed, no explanation — the interesting case |

Exit code: `0` for the two reproduced verdicts, `1` otherwise.

## Outputs

Inside `papers/<slug>/runs/<session>/<UTC timestamp>-<random>/` — a fresh
directory per invocation (two runs in the same second included), so a failed
retry cannot leave the previous run's `report.md` (with its old "reproduced")
next to new evidence. `--work-dir` is a **parent** for that directory, and
`--out-dir` is cleared of the previous run's `report.md`/`reproduction.json`
before artifacts are written:

| File | Content |
|---|---|
| `report.md` | citation, verdict, metrics vs thresholds, provenance |
| `reproduction.json` | machine-readable summary: paper, pipeline, reference hash, params, verdict, metrics |
| `ro-crate-metadata.json` | RO-Crate 1.1 with pipeline/params/reference/output hashes |
| `work/` | Nextflow work dir, `params.yaml`, `trace.txt`, `runner.log` |

## Honest limits

- The verdict is metric-based, not a re-read of the paper's Discussion. It
  proves the *numbers* line up at the declared thresholds; it does not prove the
  biology.
- Ground truth must come from the article (supplementary tables). Extracting it
  is human work — the platform cannot parse a PDF figure.
- If the paper's pipeline is not nf-core, write a `pipeline.yaml` whose
  `nextflow.pipeline` points at the authors' repo and revision; the same
  machinery applies.
- `smoke: true` runs skip the reference and the verdict by design; they prove
  only that the execution path works — and their exit 0 does not mean
  "reproduced".
- `analysis.session` must match `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`: it names the
  run directory, and path traversal must not be expressible in a manifest.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `nextflow binary not found` | install Nextflow or set `LOOM_NEXTFLOW_PATH` |
| `docker: not found` | image without the CLI — use the current image or `LOOM_NEXTFLOW_PROFILE=conda` |
| Nextflow sees an empty work dir | host/container path mismatch — use `docker-compose.reproduce.yml` |
| `reference has no locator` | fill `locator:` in `references/registry.yaml` |
| `refusing to use an unpinned reference` | fill the real `sha256` (`loom references --hash <dir>`) |
| `unknown parameter` | declare it in `pipeline.yaml`, or set `passthrough_params: true` |
| verdict `not_reproduced_unexplained` | compare `report.md` metrics with the paper's thresholds; a real difference is a finding, not a bug |
