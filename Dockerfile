# AEUF Cost Forecaster — production container.
# Single-stage; the install footprint is small enough it doesn't justify a builder
# stage. python:3.14-slim is ~50 MB; the final image is ~250 MB with pandas/duckdb.
# Base image pinned by digest (supply_chain:0004) so the build is reproducible and
# can't be silently re-pointed by a mutable-tag push. To bump: pull the new
# python:3.14-slim, read its digest, and update both the tag and the @sha256 here.
FROM python:3.14-slim@sha256:b877e50bd90de10af8d82c57a022fc2e0dc731c5320d762a27986facfc3355c1

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# tini: PID 1 + signal forwarding so SIGTERM from Container Apps shuts uvicorn cleanly.
# hadolint ignore=DL3008: the base image is digest-pinned above, so the apt package
# set (incl. tini) is already deterministic for this build — a brittle exact apt
# version string would just churn on every debian point release of the base.
RUN apt-get update \
 && apt-get install -y --no-install-recommends tini \
 && rm -rf /var/lib/apt/lists/* \
 && groupadd --system --gid 10001 aeuf \
 && useradd  --system --uid 10001 --gid aeuf --home-dir /app --shell /usr/sbin/nologin aeuf

WORKDIR /app

# Install Python deps first for layer caching — pyproject.toml + the bare minimum
# package surface so a `pip install -e .` pulls everything we need.
# COPY --chown so each layer is born aeuf-owned; saves a final `chown -R` layer
# (which would otherwise duplicate every root-owned blob ~30 MB in image size).
COPY --chown=aeuf:aeuf pyproject.toml /app/
# README.md is referenced by pyproject `readme = "README.md"`, so hatchling
# needs it present to build the editable install metadata.
COPY --chown=aeuf:aeuf README.md /app/
COPY --chown=aeuf:aeuf src/aeuf/__init__.py /app/src/aeuf/__init__.py
RUN pip install -e '.[web]'

# Source: the canonical Python lib + the design-app server + static assets.
COPY --chown=aeuf:aeuf src/         /app/src/
COPY --chown=aeuf:aeuf design_app/  /app/design_app/
# Two image-baked files left, both seed-only (never read at request-time):
#   practices.csv  — read once by `bulk_setup` to populate the practices DB
#                    table; runtime serving / edits go through that table.
#   licenses.yaml  — read ONCE by `ensure_licenses_seed()` on first container
#                    boot, copied to /data/licenses.yaml on the Azure Files
#                    mount; admin edits go to /data/ from then on. We keep
#                    the image-baked default because it's ~50 lines of
#                    curated per-vendor billing config the admin would
#                    otherwise have to re-enter row-by-row in the UI.
# bu_role_mapping and department_to_practice are DB-backed admin-editable
# from a fresh-empty state; small enough that re-entry through the UI is
# acceptable, so no image-baked seed for those.
COPY --chown=aeuf:aeuf data/practices.csv           /app/data/practices.csv
COPY --chown=aeuf:aeuf data/licenses.yaml           /app/data/licenses.yaml
# model_capabilities.yaml drives R1's concrete swap recommendations; loaded
# on every bootstrap (not a one-time seed). Without it,
# build_bootstrap_data raises FileNotFoundError and every page 500s.
COPY --chown=aeuf:aeuf data/model_capabilities.yaml /app/data/model_capabilities.yaml

# Volume mount target. Container Apps will attach Azure Files here at /data
# at runtime. The build-time mkdir is just a placeholder; the bicep
# initContainer chowns the runtime mount to uid 10001 before uvicorn starts.
RUN mkdir -p /data && chown aeuf:aeuf /data

ENV AEUF_DB=/data/events.duckdb

USER aeuf

EXPOSE 3420
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:3420/health').read()" || exit 1

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["uvicorn", "design_app.server:app", "--host", "0.0.0.0", "--port", "3420"]
