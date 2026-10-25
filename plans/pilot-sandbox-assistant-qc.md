# Pilot additions: sandbox, assistant, QC

Status: implemented and tested. No real Nextflow/QC runs were launched.

## Code sandbox

- `loom/core/sandbox.py`: process policy, long-lived worker, timeout/process-group kill,
  macOS sandbox-exec / Linux bwrap wrapper for optional shell.
- `loom/core/sandbox_worker.py`: persistent namespace, resource limits, audit hook that denies
  network, process creation, ctypes/dlopen and file access outside the configured roots; secret
  filenames are always denied.
- `ExecutionContext` owns a worker; session cleanup closes it. The runner passes a policy built from
  mounted data, registry, references, artifacts and work dirs.
- Shell/R: disabled by default; if enabled, fail closed unless the platform sandbox works.
- `LOOM_SANDBOX=0` is an explicit unsafe local escape hatch.

## Assistant

- `loom/assistant/`: strict-JSON experiment design and biological interpretation.
- `POST /assistant/design` (standalone draft), `POST /sessions/{id}/assistant/design`,
  `POST /sessions/{id}/assistant/biology`, plus list/get endpoints.
- Results persist in `assistant_outputs`, session artifacts, audit trail and export.
- UI: Welcome assistant dialog, report actions, question field (request), command palette.

## QC

- `pipelines/qc-fastq/`: self-contained Nextflow local pipeline + stdlib QC script; no reference.
- `AnalysisType.QC_ASSESSMENT`; quality verdict category; `qc_*` values and metrics.
- JSON expected-output extraction feeds the QC verdict.
- Optional `LOOM_PREFLIGHT_QC`: graph node before the main run, `qc_gate` HITL on non-pass,
  human override stored as `qc_approved`; result attached to the report/RO-Crate export.

## Verification

- pytest: 852 passed, 7 skipped.
- ruff: clean; mypy on changed modules: clean.
- webapp typecheck/build/vitest.
- Sandbox tests cover read/write escape, network, subprocess, secret files, timeout recovery and
  shell fail-closed.
