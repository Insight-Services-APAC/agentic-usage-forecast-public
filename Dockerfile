# AEUF Cost Forecaster — production container.
# Single-stage; the install footprint is small enough it doesn't justify a builder
# stage. python:3.11-slim is ~45 MB; the final image is ~250 MB with pandas/duckdb.
FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# tini: PID 1 + signal forwarding so SIGTERM from Container Apps shuts uvicorn cleanly.
RUN apt-get update \
 && apt-get install -y --no-install-recommends tini \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python deps first for layer caching — pyproject.toml + the bare minimum
# package surface so a `pip install -e .` pulls everything we need.
COPY pyproject.toml /app/
COPY src/aeuf/__init__.py /app/src/aeuf/__init__.py
RUN pip install -e . fastapi 'uvicorn[standard]' python-multipart jinja2

# Source: the canonical Python lib + the design-app server + static assets.
COPY src/         /app/src/
COPY design_app/  /app/design_app/
COPY data/practices.csv /app/data/practices.csv

# Volume mount target. Container Apps will attach Azure Files here at /data.
RUN mkdir -p /data
ENV AEUF_DB=/data/events.duckdb

EXPOSE 3420
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:3420/health').read()" || exit 1

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["uvicorn", "design_app.server:app", "--host", "0.0.0.0", "--port", "3420"]
