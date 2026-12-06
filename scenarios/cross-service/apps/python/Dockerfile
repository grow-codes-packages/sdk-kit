# Cross-service scenario app, Python. Installs the six published grow-* packages from PyPI (never
# from source) and runs app.py.
#
# Build args: SDK_VERSION (default 0.2.0) and optional per-package overrides; an empty override
# means SDK_VERSION. The packages need no extras for this scenario (OTLP http/protobuf export and
# httpx-based clients are core dependencies).
FROM python:3.13-slim-bookworm

ARG SDK_VERSION=0.2.0
ARG OPENBAO_VERSION=
ARG OPENOBSERVE_VERSION=
ARG GRAFANA_LOKI_VERSION=
ARG OPENTELEMETRY_COLLECTOR_VERSION=
ARG JAEGER_VERSION=
ARG GRAFANA_TEMPO_VERSION=

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore

RUN set -eu; \
    pip install \
      "grow-openbao==${OPENBAO_VERSION:-$SDK_VERSION}" \
      "grow-openobserve==${OPENOBSERVE_VERSION:-$SDK_VERSION}" \
      "grow-grafana-loki==${GRAFANA_LOKI_VERSION:-$SDK_VERSION}" \
      "grow-opentelemetry-collector==${OPENTELEMETRY_COLLECTOR_VERSION:-$SDK_VERSION}" \
      "grow-jaeger==${JAEGER_VERSION:-$SDK_VERSION}" \
      "grow-grafana-tempo==${GRAFANA_TEMPO_VERSION:-$SDK_VERSION}"; \
    pip list | grep -i '^grow-'

WORKDIR /app
COPY scenario.py app.py ./
RUN python -c "import app" && useradd --system --uid 10001 --no-create-home scenario
USER scenario
CMD ["python", "app.py"]
