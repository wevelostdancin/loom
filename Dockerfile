# Loom API + worker image (T15).
#
# uv.lock decision: uv.lock is currently listed in .gitignore, so it is NOT
# part of the build context and cannot be used for a frozen install. This
# image therefore installs dependencies from pyproject.toml via pip. To make
# builds fully reproducible, un-ignore uv.lock and switch the install step to
# `uv sync --frozen --no-dev` (documented in README "Known limitations").
#
# NOTE: Nextflow (required by /ready and real pipeline runs) is NOT installed
# in this image — extend it with a JVM + nextflow, or mount them, for
# production runs.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY pyproject.toml ./
COPY loom ./loom
COPY web ./web
COPY pipelines ./pipelines
COPY references ./references

RUN pip install --no-cache-dir .

EXPOSE 8000

CMD ["loom", "serve", "--host", "0.0.0.0", "--port", "8000"]