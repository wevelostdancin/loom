# Loom runtime image: HTTP API and queue worker.
#
# Dependencies are installed from the committed `uv.lock` with `uv sync --frozen`,
# so the image contains exactly the versions that CI tested. A missing or stale
# lock fails the build instead of silently resolving new versions (`uv lock
# --check` in CI enforces freshness).
#
# Runtime dependencies: a headless JVM + Nextflow 24.10.0 are installed below
# (Nextflow is required by /ready and by real pipeline runs); the release is
# pinned by version + sha256 (see the NXF_VER note).
#
# The browser SPA (`webapp/`) is built in a throwaway Node stage and copied in
# as static files: the runtime image stays Python-only (no Node, no dev server),
# and FastAPI serves the shell + hashed assets from `/app/webapp/dist`.
FROM node:22-slim AS webapp

WORKDIR /webapp
# Dependencies first (cached): `npm ci` reads the committed lock verbatim.
COPY webapp/package.json webapp/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY webapp/ ./
# `npm run build` = tsc --noEmit + vite build; a type error fails the image.
RUN npm run build

FROM python:3.12-slim

# Pinned uv (the resolver/installer used below); same minor version as the local
# toolchain that generated uv.lock.
COPY --from=ghcr.io/astral-sh/uv:0.12.17 /uv /uvx /bin/

# NXF_VER mirrors the Nextflow release baked in below (kept in sync with
# ARG NEXTFLOW_VERSION) and NXF_HOME is fixed (instead of ~/.nextflow) so the
# framework lives at a predictable path shared by every runtime user.
# Deployment shape (spec §2.1): the image cannot rebuild itself — it ships no
# `scripts/update.sh` — so /system/version must report "docker" and `loom
# update` refuses with the host command (`docker compose build && docker
# compose up -d`). docker-compose.yml passes the same value in each service's
# `environment:` block, where it takes precedence over a stale `.env`.
# MAMBA_ROOT_PREFIX points at the writable /data volume: micromamba's package
# cache lives there, while ensure_environment builds the per-run prefixes under
# LOOM_ARTIFACT_ROOT/envs (/data/runs/envs). Both survive a rebuilt container.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    NXF_VER=24.10.0 \
    NXF_HOME=/opt/nxf-home \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    LOOM_DEPLOY=docker \
    MAMBA_ROOT_PREFIX=/data/mamba \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

# System layer (installed and cleaned in a single layer):
#   default-jre-headless    — headless JVM required to run Nextflow 24.10.0
#                             (resolves to openjdk-21 on this Debian base; the
#                             openjdk-17 packages are not published for trixie)
#   curl                    — HTTP probes for the compose healthchecks
#   procps                  — pgrep, used by the worker liveness healthcheck
#   unzip                   — the Nextflow launcher unpacks its distribution with it
#   docker-cli              — the Docker *client* (CLI). Nextflow's `docker`
#                             profile shells out to it, so a paper run with
#                             `-profile test,docker` fails with "docker not
#                             found" in a worker without it. The client talks to
#                             the daemon over a mounted socket (see
#                             docker-compose.reproduce.yml); no daemon runs here.
#                             NOTE: Debian trixie split the client out of
#                             `docker.io` (which now only ships dockerd); the
#                             `docker.io` package alone leaves `/usr/bin/docker`
#                             absent, which is exactly what `loom doctor` flags.
#   samtools                — SAM/BAM/CRAM utilities that pair with pysam (below):
#                             `samtools faidx`, flagstat and sort for the BAMs the
#                             agent produces. Version pinned to the trixie revision
#                             both CI (amd64) and this host (arm64) resolve.
#   seqkit                  — FASTA/FASTQ statistics and manipulation, so the
#                             agent stops hand-writing FASTQ/FASTA parsers.
#                             NOTE: the upstream GitHub release ships *per-arch*
#                             assets (linux_amd64 / linux_arm64), so pinning one of
#                             them would bake a single-architecture image; Debian's
#                             repackaged 2.9.0 is arch-neutral and lets the amd64 CI
#                             build and arm64 local builds share one Dockerfile. Apt
#                             verifies the download via the archive keyring, and the
#                             explicit version pins fail the build loudly if the
#                             archive moves (same philosophy as uv.lock).
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
    default-jre-headless \
    curl \
    docker-cli \
    procps \
    samtools=1.21-1 \
    seqkit=2.9.0+ds-1+b4 \
    unzip \
    && rm -rf /var/lib/apt/lists/* \
    && seqkit version \
    && samtools --version | head -1

# micromamba: the environment manager the agent calls through
# ensure_environment(packages=[...]) for Bioconda tools the base image lacks.
# The same manager must exist in Auto and Explore (both drive the same tool
# registry); without it the agent correctly reports "no conda" and falls back
# to hand-written parsers. Static binary, version + per-arch sha256 pinned.
ARG MICROMAMBA_VERSION=2.10.0-0
ARG MICROMAMBA_SHA256_AMD64=701f39c06f8e6a670a0e186c8479b9e5c0502a2f0cda6cef65d83bdd2875e8bd
ARG MICROMAMBA_SHA256_ARM64=3bb56786e21b9b24024f599fe9185b4a59dc3f9f59937a42311ee583adbbb23c
RUN arch="$(dpkg --print-architecture)" \
    && case "$arch" in \
         amd64) mamba_arch=linux-64; mamba_sha="${MICROMAMBA_SHA256_AMD64}" ;; \
         arm64) mamba_arch=linux-aarch64; mamba_sha="${MICROMAMBA_SHA256_ARM64}" ;; \
         *) echo "unsupported architecture: $arch" >&2; exit 1 ;; \
       esac \
    && curl -fsSL --retry 3 -o /usr/local/bin/micromamba \
       "https://github.com/mamba-org/micromamba-releases/releases/download/${MICROMAMBA_VERSION}/micromamba-${mamba_arch}" \
    && echo "${mamba_sha}  /usr/local/bin/micromamba" | sha256sum -c - \
    && chmod +x /usr/local/bin/micromamba \
    && micromamba --version

# Nextflow pinned to 24.10.0, installed from the versioned GitHub release asset
# (the self-executing distribution, which embeds the framework) and verified by
# sha256, so the pin is both explicit and reproducible.
#
# NOTE: the official `get.nextflow.io` bootstrap is deliberately NOT used here.
# Its capture CDN (www.nextflow.io) truncates this 34 MB download on this
# network — reproduced from the host AND from inside build containers (the
# transfer dies after ~16 KB), so the launcher can never fetch the framework
# jar. The version check below fails the build if the pin is not honoured.
ARG NEXTFLOW_VERSION=24.10.0
ARG NEXTFLOW_SHA256=336019d1b526923b70b4f0cd1f80a9e37285826bb081032effa329ff177208cb
RUN curl -fsSL --retry 3 -o /usr/local/bin/nextflow \
    "https://github.com/nextflow-io/nextflow/releases/download/v${NEXTFLOW_VERSION}/nextflow-${NEXTFLOW_VERSION}-dist" \
    && echo "${NEXTFLOW_SHA256}  /usr/local/bin/nextflow" | sha256sum -c - \
    && chmod +x /usr/local/bin/nextflow \
    && nextflow -version 2>&1 | grep -q "version ${NEXTFLOW_VERSION}" \
    && nextflow -version

# Dependency layer first (cached): the lock is the single source of versions.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project \
        --extra llm-openai --extra llm-anthropic --extra provenance

COPY loom ./loom
COPY pipelines ./pipelines
# Bundled skills (docs/agent-auto.md §7): the agent's catalog and the Skills UI.
COPY skills ./skills
COPY references ./references
# One-click synthetic demo (POST /demo reads examples/synthetic-rnaseq).
COPY examples ./examples
# The runtime image carries production code only: the test suite is run in CI
# (and locally), not inside the shipped container (dev extras are absent).
# Built SPA (static files only; the SPA talks to this same origin, no CORS).
COPY --from=webapp /webapp/dist ./webapp/dist

# Second sync installs the project itself (editable-free) into /app/.venv.
# Extras: llm-openai/llm-anthropic (provider clients; Anthropic is the
# default model) and provenance (rocrate — the RO-Crate ETL needs it).
RUN uv sync --frozen --extra llm-openai --extra llm-anthropic --extra provenance

# Bioinformatics Python tooling on top of the locked set:
#   pysam   — htslib bindings: BAM/CRAM I/O and FASTA reading (`pysam.FastaFile`)
#   pyfaidx — indexed FASTA access via `.faidx` files (maintained pyfasta
#             replacement), so the agent stops hand-writing FASTQ/FASTA parsers.
#
# Installed *after* the final `uv sync` on purpose: that command is an exact sync
# and prunes anything the lock does not name. The lock stays the single source of
# truth for project dependencies; these are image-level tools, so they are pinned
# here and never touch pyproject.toml / uv.lock. `--no-cache` keeps the wheels out
# of the image.
#
# NOTE: pyfasta itself is deliberately absent — not an oversight. 0.5.2 is its only
# release (2016) and it is Python-2-only (`from fasta import ...`, `import cPickle`,
# `from collections import Mapping`), so it cannot even be imported on 3.12.
# pyfaidx is the maintained replacement; `samtools faidx` backs the same indexing.
ARG PYSAM_VERSION=0.24.1
ARG PYFAIDX_VERSION=0.9.2.2
RUN uv pip install --python /app/.venv --no-cache \
        "pysam==${PYSAM_VERSION}" \
        "pyfaidx==${PYFAIDX_VERSION}" \
    && /app/.venv/bin/python -c "import pysam, pyfaidx; print('pysam', pysam.__version__, '| pyfaidx', pyfaidx.__version__)"

# The agent executes generated code: the container must not run as root.
# /data is the shared volume mount point: a fresh named volume inherits this
# directory's ownership, so the unprivileged user can write its sqlite db,
# artifacts and Nextflow work dirs without a chown step on the host.
RUN useradd --create-home --uid 10001 loom \
    && mkdir -p /data \
    && chown -R loom:loom /app /opt/nxf-home /data
USER loom

EXPOSE 8000

# Liveness only (process + event loop); /ready stays a deliberate probe.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
    CMD curl -fsS http://localhost:8000/health >/dev/null || exit 1

CMD ["loom", "serve", "--host", "0.0.0.0", "--port", "8000"]
