# Cross-service scenario app, TypeScript. Installs the six published @grow-codes packages from
# the public npm registry (never from source) and runs src/app.ts with Node's type stripping.
#
# Build args: SDK_VERSION (default 0.2.0) and optional per-package overrides; an empty override
# means SDK_VERSION.
FROM node:24-bookworm-slim

ARG SDK_VERSION=0.2.0
ARG OPENBAO_VERSION=
ARG OPENOBSERVE_VERSION=
ARG GRAFANA_LOKI_VERSION=
ARG OPENTELEMETRY_COLLECTOR_VERSION=
ARG JAEGER_VERSION=
ARG GRAFANA_TEMPO_VERSION=

ENV NODE_ENV=production \
    NPM_CONFIG_UPDATE_NOTIFIER=false \
    NPM_CONFIG_FUND=false \
    NPM_CONFIG_AUDIT=false

WORKDIR /app
COPY package.json ./
RUN set -eu; \
    npm install --omit=dev --save-exact --no-package-lock \
      "@grow-codes/openbao@${OPENBAO_VERSION:-$SDK_VERSION}" \
      "@grow-codes/openobserve@${OPENOBSERVE_VERSION:-$SDK_VERSION}" \
      "@grow-codes/grafana-loki@${GRAFANA_LOKI_VERSION:-$SDK_VERSION}" \
      "@grow-codes/opentelemetry-collector@${OPENTELEMETRY_COLLECTOR_VERSION:-$SDK_VERSION}" \
      "@grow-codes/jaeger@${JAEGER_VERSION:-$SDK_VERSION}" \
      "@grow-codes/grafana-tempo@${GRAFANA_TEMPO_VERSION:-$SDK_VERSION}"; \
    npm ls --omit=dev --depth=0; \
    npm cache clean --force
COPY src/ ./src/

USER node
CMD ["node", "--disable-warning=ExperimentalWarning", "src/app.ts"]
