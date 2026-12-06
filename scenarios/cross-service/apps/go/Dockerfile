# syntax=docker/dockerfile:1
# Cross-service scenario app, Go (GRO-1385). Installs the six PUBLISHED Grow SDK modules from
# proxy.golang.org (never a local path or replace) and builds one static binary.
#
# Build args: SDK_VERSION (default 0.2.0) and optional per-package overrides; empty = SDK_VERSION.
# Targets: the default (last) stage is the runtime image; `--target test` runs the unit tests.

FROM golang:1.26-bookworm AS build
ARG SDK_VERSION=0.2.0
ARG OPENBAO_VERSION=
ARG OPENOBSERVE_VERSION=
ARG GRAFANA_LOKI_VERSION=
ARG OPENTELEMETRY_COLLECTOR_VERSION=
ARG JAEGER_VERSION=
ARG GRAFANA_TEMPO_VERSION=
ENV GOFLAGS=-p=4 \
    GOPROXY=https://proxy.golang.org \
    GOTOOLCHAIN=local \
    CGO_ENABLED=0
WORKDIR /src

# Pin every module to its resolved version first, so the dependency download is a cached layer
# that only changes with the versions.
COPY go.mod go.sum ./
RUN set -eu; \
    pin() { \
      ver="${2:-$SDK_VERSION}"; ver="${ver#v}"; \
      echo "pin github.com/grow-codes-packages/$1/go@v$ver"; \
      go get "github.com/grow-codes-packages/$1/go@v$ver"; \
    }; \
    pin openbao "$OPENBAO_VERSION"; \
    pin openobserve "$OPENOBSERVE_VERSION"; \
    pin grafana-loki "$GRAFANA_LOKI_VERSION"; \
    pin opentelemetry-collector "$OPENTELEMETRY_COLLECTOR_VERSION"; \
    pin jaeger "$JAEGER_VERSION"; \
    pin grafana-tempo "$GRAFANA_TEMPO_VERSION"; \
    if grep -q '^replace' go.mod; then echo "go.mod must not replace the published modules" >&2; exit 1; fi; \
    go mod download

COPY *.go ./
RUN go mod tidy \
 && go build -trimpath -ldflags="-s -w" -o /out/cross-service-scenario . \
 && go version -m /out/cross-service-scenario | grep 'grow-codes-packages'

FROM build AS test
RUN TZ=UTC go vet ./... && TZ=UTC go test -count=1 ./...

FROM debian:bookworm-slim
COPY --from=build /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/ca-certificates.crt
COPY --from=build /out/cross-service-scenario /usr/local/bin/cross-service-scenario
ENTRYPOINT []
CMD ["/usr/local/bin/cross-service-scenario"]
