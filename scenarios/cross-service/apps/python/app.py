"""Cross-service scenario, Python.

Reads its config from OpenBao, traces through the OpenTelemetry Collector into Jaeger and Tempo,
logs to OpenObserve and Loki, then reads every signal back with the published ``grow-*`` packages
and prints one ``SCENARIO_RESULT`` line. stdout carries only that line; nothing here prints a
credential. Exit code 0 iff the result is ok.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import Any, TypeVar

import grow_grafana_loki as loki_sdk
import grow_grafana_tempo as tempo_sdk
import grow_jaeger as jaeger_sdk
import grow_openbao as openbao_sdk
import grow_openobserve as openobserve_sdk
import grow_opentelemetry_collector as collector_sdk
from scenario import (
    CHILD_SPAN,
    FALLBACK_CONFIG,
    OPENBAO_MOUNT,
    OPENBAO_PATH,
    PACKAGE_KEYS,
    ROOT_SPAN,
    ScenarioConfig,
    ScenarioResult,
    Settings,
    correlated,
    describe_error,
    loki_query,
    message_for,
    openobserve_query,
    parse_env_file,
    parse_scenario_config,
    resolve_settings,
    retry_until,
    service_name_for,
    trace_has_spans,
)

T = TypeVar("T")

#: Path of the bootstrap env file (``KEY=value`` lines written by the bootstrap service).
BOOTSTRAP_ENV = Path(
    os.environ.get("GROW_BOOTSTRAP_ENV") or os.environ.get("SCENARIO_BOOTSTRAP_ENV") or "/bootstrap/env"
)
#: Per-call budget of the SDK clients (the read-back waits have their own budget).
CALL_TIMEOUTS: dict[str, float] = {"connect_timeout": 5.0, "request_timeout": 15.0, "total_timeout": 30.0}
#: Flush budget of the tracer provider and the log clients, in seconds.
FLUSH_TIMEOUT_S = 30.0
#: Label added to Loki's cardinality-guard allowlist so the run can be selected by label.
RUN_LABEL = "scenario_run"


@dataclass(frozen=True)
class Clients:
    """The tracing handle and the SDK clients of one run."""

    tracing: Any
    openobserve: Any
    loki: Any
    jaeger: Any
    tempo: Any

    def closables(self) -> tuple[tuple[str, Any], ...]:
        return (
            ("openobserve", self.openobserve),
            ("loki", self.loki),
            ("jaeger", self.jaeger),
            ("tempo", self.tempo),
        )


def package_versions() -> dict[str, str]:
    """Installed version of every scenario package (distribution ``grow-<key>``)."""
    out: dict[str, str] = {}
    for key in PACKAGE_KEYS:
        try:
            out[key] = metadata.version(f"grow-{key}")
        except metadata.PackageNotFoundError:
            out[key] = "unknown"
    return out


class Scenario:
    """One scenario run; collects checks and errors into :attr:`result`."""

    def __init__(self, result: ScenarioResult) -> None:
        self.result = result
        self.secrets: list[str] = []

    def error(self, step: str, err: BaseException | str) -> None:
        self.result.errors.append(describe_error(step, err, self.secrets))

    # Step 0: bootstrap credentials and settings.
    def settings(self) -> Settings:
        try:
            bootstrap = parse_env_file(BOOTSTRAP_ENV.read_text(encoding="utf-8"))
        except OSError as err:
            self.error(f"bootstrap env {BOOTSTRAP_ENV}", err)
            bootstrap = {}
        settings = resolve_settings(os.environ, bootstrap)
        self.secrets = settings.known_secrets()
        self.result.lang = settings.lang
        self.result.run_id = settings.run_id
        return settings

    # Step 1: the scenario config from OpenBao KV v2 ``secret/cross-service/config``.
    def read_config(self, settings: Settings) -> ScenarioConfig:
        if settings.openbao_token is None:
            self.result.errors.append("openbao: GROW_OPENBAO_TOKEN is not set in the bootstrap env")
            return FALLBACK_CONFIG
        client = openbao_sdk.OpenBaoClient(
            openbao_sdk.OpenBaoConfig(
                url=settings.openbao_url,
                token=openbao_sdk.Secret(settings.openbao_token),
                **CALL_TIMEOUTS,
            )
        )
        try:
            secret = client.kv_v2(OPENBAO_MOUNT).read(OPENBAO_PATH)
            config = parse_scenario_config(secret.data)
        except Exception as err:
            self.error(f"openbao read {OPENBAO_MOUNT}/{OPENBAO_PATH}", err)
            return FALLBACK_CONFIG
        finally:
            client.close()
        self.result.checks["openbaoConfig"] = True
        return config

    def flush_logs(self, name: str, client: Any, last_error: list[BaseException]) -> None:
        """Flush one log client and report lost records."""
        try:
            client.flush(FLUSH_TIMEOUT_S)
        except Exception as err:
            self.error(f"{name} log flush", err)
            return
        stats = client.stats()
        if stats.failed or stats.dropped:
            detail = f"{stats.failed} failed, {stats.dropped} dropped"
            if last_error:
                self.error(f"{name} log export ({detail})", last_error[-1])
            else:
                self.result.errors.append(f"{name} log export: {detail}")

    def read_back(self, name: str, settings: Settings, attempt: Callable[[float], T]) -> T | None:
        """One read-back wait; ``None`` (and the error recorded) when it does not succeed."""
        try:
            return retry_until(settings.timeout_s, settings.interval_s, attempt)
        except Exception as err:
            self.error(name, err)
            return None

    def run(self) -> None:
        settings = self.settings()
        config = self.read_config(settings)
        service_name = service_name_for(config, settings.lang)
        self.result.service_name = service_name
        message = message_for(config, settings.run_id)
        attributes = {"run": settings.run_id, "lang": settings.lang}

        # Step 2: tracing through the collector (OTLP http/protobuf, always_on).
        tracing = collector_sdk.init_tracing(
            collector_sdk.TracingConfig(
                service_name=service_name,
                endpoint=settings.collector_url,
                protocol="http/protobuf",
                sampler="always_on",
            ),
            collector=collector_sdk.OtelCollectorConfig(url=settings.collector_url),
        )

        # Step 3: the two log clients (plus the two trace query clients for step 6).
        if not settings.openobserve_user or not settings.openobserve_password:
            self.result.errors.append(
                "openobserve: GROW_OPENOBSERVE_USERNAME / GROW_OPENOBSERVE_PASSWORD missing "
                "in the bootstrap env"
            )
        openobserve = openobserve_sdk.OpenObserveClient(
            openobserve_sdk.OpenObserveConfig(
                url=settings.openobserve_url,
                org=settings.openobserve_org,
                user=settings.openobserve_user,
                password=(
                    openobserve_sdk.Secret(settings.openobserve_password)
                    if settings.openobserve_password
                    else None
                ),
                stream=config.log_stream,
                **CALL_TIMEOUTS,
            )
        )
        loki = loki_sdk.LokiClient(
            loki_sdk.LokiConfig(
                url=settings.loki_url,
                allowed_labels=(*loki_sdk.DEFAULT_ALLOWED_LABELS, RUN_LABEL),
                **CALL_TIMEOUTS,
            )
        )
        jaeger = jaeger_sdk.JaegerClient(jaeger_sdk.JaegerConfig(url=settings.jaeger_url, **CALL_TIMEOUTS))
        tempo = tempo_sdk.TempoClient(tempo_sdk.TempoConfig(url=settings.tempo_url, **CALL_TIMEOUTS))
        clients = Clients(tracing, openobserve, loki, jaeger, tempo)
        try:
            self._emit_and_verify(settings, config, message, attributes, clients)
        finally:
            tracing.shutdown()
            for name, client in clients.closables():
                try:
                    client.close()
                except Exception as err:
                    self.error(f"close {name} client", err)

    def _emit_and_verify(
        self,
        settings: Settings,
        config: ScenarioConfig,
        message: str,
        attributes: dict[str, str],
        clients: Clients,
    ) -> None:
        tracing, openobserve, loki = clients.tracing, clients.openobserve, clients.loki
        jaeger, tempo = clients.jaeger, clients.tempo
        oo_errors: list[BaseException] = []
        loki_errors: list[BaseException] = []
        oo_logs = openobserve.log_client(
            config.log_stream,
            options=openobserve_sdk.BatchOptions(on_error=lambda err, _records: oo_errors.append(err)),
            resource={"service.name": self.result.service_name},
        )
        loki_logs = loki.log_client(
            options=loki_sdk.BatchOptions(on_error=lambda err, _records: loki_errors.append(err)),
            resource={"service.name": self.result.service_name, RUN_LABEL: settings.run_id},
        )

        # Step 4: root span with a child span that logs to both clients.
        tracer = tracing.tracer("cross-service-scenario")
        emitted: str | None = None
        try:
            with collector_sdk.with_span(ROOT_SPAN, tracer=tracer) as root:
                emitted = format(root.get_span_context().trace_id, "032x")
                root.set_attribute("scenario.run", settings.run_id)
                root.set_attribute("scenario.lang", settings.lang)
                with collector_sdk.with_span(CHILD_SPAN, tracer=tracer):
                    trace_id = collector_sdk.current_trace_id()
                    span_id = collector_sdk.current_span_id()
                    oo_logs.send(
                        openobserve_sdk.LogInput(
                            message, attributes=attributes, trace_id=trace_id, span_id=span_id
                        )
                    )
                    loki_logs.send(
                        loki_sdk.LogInput(message, attributes=attributes, trace_id=trace_id, span_id=span_id)
                    )
        except Exception as err:
            self.error("emit spans and logs", err)
        self.result.trace_id = emitted

        # Step 5: end, flush and shut tracing down; flush both log clients.
        try:
            tracing.force_flush(FLUSH_TIMEOUT_S)
        except Exception as err:
            self.error("tracing force_flush", err)
        try:
            tracing.shutdown()
        except Exception as err:
            self.error("tracing shutdown", err)
        self.flush_logs("openobserve", oo_logs, oo_errors)
        self.flush_logs("loki", loki_logs, loki_errors)
        if emitted is None:
            return
        trace_id = emitted
        run_id = settings.run_id
        interval = settings.interval_s
        oo_sql = openobserve_query(openobserve.config.stream, run_id)

        def has_run(record: Any) -> bool:
            return run_id in record.body

        # Step 6: read every signal back (in parallel, each within the scenario timeout).
        with ThreadPoolExecutor(max_workers=4, thread_name_prefix="read-back") as pool:
            oo_future = pool.submit(
                self.read_back,
                "openobserve wait_for_log",
                settings,
                lambda t: openobserve.log_query(config.log_stream).wait_for_log(
                    oo_sql, timeout_s=t, interval_s=interval, predicate=has_run
                ),
            )
            loki_future = pool.submit(
                self.read_back,
                "loki wait_for_log",
                settings,
                lambda t: loki.log_query().wait_for_log(
                    loki_query(run_id), timeout_s=t, interval_s=interval, predicate=has_run
                ),
            )
            jaeger_future = pool.submit(
                self.read_back,
                "jaeger wait_for_trace",
                settings,
                lambda t: jaeger.query.wait_for_trace(
                    trace_id, timeout_s=t, interval_s=interval, min_spans=2
                ),
            )
            tempo_future = pool.submit(
                self.read_back,
                "tempo wait_for_trace",
                settings,
                lambda t: tempo.query.wait_for_trace(trace_id, timeout_s=t, interval_s=interval, min_spans=2),
            )
            oo_record = oo_future.result()
            loki_record = loki_future.result()
            jaeger_trace = jaeger_future.result()
            tempo_trace = tempo_future.result()

        both = (ROOT_SPAN, CHILD_SPAN)
        checks = self.result.checks
        checks["openobserveLog"] = oo_record is not None and oo_record.body == message
        checks["lokiLog"] = loki_record is not None and loki_record.body == message
        checks["jaegerTrace"] = trace_has_spans(jaeger_trace, both)
        checks["tempoTrace"] = trace_has_spans(tempo_trace, both)
        checks["logTraceCorrelation"] = correlated(
            trace_id, oo_record, loki_record, jaeger_trace, tempo_trace
        )
        errors = self.result.errors
        if oo_record is not None and not checks["openobserveLog"]:
            errors.append("openobserve: record body differs from the sent message")
        if loki_record is not None and not checks["lokiLog"]:
            errors.append("loki: record body differs from the sent message")
        if jaeger_trace is not None and not checks["jaegerTrace"]:
            errors.append(f'jaeger: trace lacks span "{ROOT_SPAN}" or "{CHILD_SPAN}"')
        if tempo_trace is not None and not checks["tempoTrace"]:
            errors.append(f'tempo: trace lacks span "{ROOT_SPAN}" or "{CHILD_SPAN}"')
        found = (oo_record, loki_record, jaeger_trace, tempo_trace)
        if all(x is not None for x in found) and not checks["logTraceCorrelation"]:
            errors.append(
                f"correlation: emitted {trace_id}, openobserve {oo_record.trace_id}, "  # type: ignore[union-attr]
                f"loki {loki_record.trace_id}, jaeger {jaeger_trace.trace_id}, "  # type: ignore[union-attr]
                f"tempo {tempo_trace.trace_id}"  # type: ignore[union-attr]
            )


def main() -> int:
    result = ScenarioResult(
        lang=os.environ.get("SCENARIO_LANG", "python"),
        run_id=os.environ.get("SCENARIO_RUN_ID", ""),
        versions=package_versions(),
    )
    scenario = Scenario(result)
    try:
        scenario.run()
    except Exception as err:
        scenario.error("scenario", err)
    result.finalize()
    sys.stdout.write(result.line() + "\n")
    sys.stdout.flush()
    return 0 if result.ok else 1


if __name__ == "__main__":
    sys.exit(main())
