# Cross-service scenario app (Java), GRO-1385.
# Installs the six PUBLISHED Grow Codes packages from Maven Central (never from source),
# builds a runnable jar with its dependencies in lib/, and runs it on a JRE.
#
#   docker build --build-arg SDK_VERSION=0.2.0 -t xsvc-app-java .
#
# Build args: SDK_VERSION (all six packages) and optional per-package overrides; an empty
# override means SDK_VERSION.
FROM maven:3.10-eclipse-temurin-21 AS build

ARG SDK_VERSION=0.2.0
ARG OPENBAO_VERSION=
ARG OPENOBSERVE_VERSION=
ARG GRAFANA_LOKI_VERSION=
ARG OPENTELEMETRY_COLLECTOR_VERSION=
ARG JAEGER_VERSION=
ARG GRAFANA_TEMPO_VERSION=

# shared dev server limits (AGENTS.md): one Maven thread
ENV MAVEN_ARGS="-B -T 1 --no-transfer-progress"

WORKDIR /src
COPY pom.xml ./
COPY src ./src

# hadolint ignore=SC2086
RUN set -eu; \
    v() { if [ -n "$1" ]; then printf '%s' "$1"; else printf '%s' "$SDK_VERSION"; fi; }; \
    mvn \
      -Dsdk.version="$SDK_VERSION" \
      -Dopenbao.version="$(v "$OPENBAO_VERSION")" \
      -Dopenobserve.version="$(v "$OPENOBSERVE_VERSION")" \
      -Dgrafana-loki.version="$(v "$GRAFANA_LOKI_VERSION")" \
      -Dopentelemetry-collector.version="$(v "$OPENTELEMETRY_COLLECTOR_VERSION")" \
      -Djaeger.version="$(v "$JAEGER_VERSION")" \
      -Dgrafana-tempo.version="$(v "$GRAFANA_TEMPO_VERSION")" \
      package; \
    mkdir -p /out/lib; \
    cp target/cross-service-java.jar /out/; \
    cp target/lib/*.jar /out/lib/; \
    ls /out/lib | grep -E '^(openbao|openobserve|grafana-loki|opentelemetry-collector|jaeger|grafana-tempo)-[0-9]' >&2

FROM eclipse-temurin:21-jre-noble

RUN groupadd --system app && useradd --system --gid app --home-dir /app --no-create-home app
WORKDIR /app
COPY --from=build /out/ /app/
USER app

ENV SCENARIO_LANG=java
CMD ["java", "-XX:+ExitOnOutOfMemoryError", "-jar", "/app/cross-service-java.jar"]
