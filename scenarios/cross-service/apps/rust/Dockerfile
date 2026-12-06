# syntax=docker/dockerfile:1
# Cross-service scenario app, Rust (GRO-1385). Installs the six PUBLISHED Grow SDK crates from
# crates.io (never a path or git dependency) and builds a release binary.
#
# Build args: SDK_VERSION (default 0.2.0) and optional per-package overrides; empty = SDK_VERSION.
# Targets: the default (last) stage is the runtime image; `--target test` runs the unit tests.
# No dependency "stub" layer (see the cargo 1.100 target-layout trap): the registry and target
# directories are BuildKit cache mounts instead, shared between builds with sharing=locked.

FROM rust:1.99-bookworm AS build
ARG SDK_VERSION=0.2.0
ARG OPENBAO_VERSION=
ARG OPENOBSERVE_VERSION=
ARG GRAFANA_LOKI_VERSION=
ARG OPENTELEMETRY_COLLECTOR_VERSION=
ARG JAEGER_VERSION=
ARG GRAFANA_TEMPO_VERSION=
ENV CARGO_BUILD_JOBS=4 \
    CARGO_TERM_COLOR=never \
    CARGO_NET_RETRY=5
WORKDIR /src
COPY Cargo.toml build.rs ./
COPY src ./src

# Rewrite every `grow-<key> = "=<version>"` line from its build arg, then lock fresh.
RUN set -eu; \
    pin() { \
      ver="${2:-$SDK_VERSION}"; ver="${ver#v}"; \
      grep -q "^grow-$1 = \"=" Cargo.toml || { echo "Cargo.toml has no grow-$1 line" >&2; exit 1; }; \
      sed -i -E "s/^grow-$1 = \"=[^\"]*\"/grow-$1 = \"=$ver\"/" Cargo.toml; \
      echo "pin grow-$1 =$ver"; \
    }; \
    pin openbao "$OPENBAO_VERSION"; \
    pin openobserve "$OPENOBSERVE_VERSION"; \
    pin grafana-loki "$GRAFANA_LOKI_VERSION"; \
    pin opentelemetry-collector "$OPENTELEMETRY_COLLECTOR_VERSION"; \
    pin jaeger "$JAEGER_VERSION"; \
    pin grafana-tempo "$GRAFANA_TEMPO_VERSION"; \
    if grep -Eq '^grow-[a-z-]+ = \{.*(path|git) *=' Cargo.toml; then \
      echo "Cargo.toml must use the published crates only" >&2; exit 1; \
    fi; \
    rm -f Cargo.lock; \
    cargo generate-lockfile; \
    for k in openbao openobserve grafana-loki opentelemetry-collector jaeger grafana-tempo; do \
      cargo pkgid "grow-$k"; \
    done

RUN --mount=type=cache,id=grow-sdk-xsvc-rust-registry,target=/usr/local/cargo/registry,sharing=locked \
    --mount=type=cache,id=grow-sdk-xsvc-rust-target,target=/src/target,sharing=locked \
    set -eu; \
    touch build.rs src/*.rs; \
    cargo build --release --locked; \
    mkdir -p /out; \
    cp target/release/cross-service-scenario /out/cross-service-scenario; \
    size=$(stat -c %s /out/cross-service-scenario); \
    echo "binary size: $size bytes"; \
    if [ "$size" -lt 2000000 ]; then echo "binary is suspiciously small (stub?)" >&2; exit 1; fi

FROM build AS test
RUN --mount=type=cache,id=grow-sdk-xsvc-rust-registry,target=/usr/local/cargo/registry,sharing=locked \
    --mount=type=cache,id=grow-sdk-xsvc-rust-target,target=/src/target,sharing=locked \
    TZ=UTC cargo test --release --locked

FROM debian:bookworm-slim
COPY --from=build /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/ca-certificates.crt
COPY --from=build /out/cross-service-scenario /usr/local/bin/cross-service-scenario
ENTRYPOINT []
CMD ["/usr/local/bin/cross-service-scenario"]
