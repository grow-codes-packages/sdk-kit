//! Rust app of the GRO-1385 cross-service scenario.
//!
//! Uses only the six PUBLISHED Grow SDK crates: reads its configuration from OpenBao, traces
//! through the OpenTelemetry Collector, logs to OpenObserve and Grafana Loki, then reads the log
//! records back and finds the trace in Jaeger and Grafana Tempo. Prints exactly one stdout line
//! `SCENARIO_RESULT {json}` and exits 0 only when every check passed. Credentials are never
//! printed.

mod scenario;

use std::process::ExitCode;
use std::time::Duration;

use grow_grafana_loki::logging::{
    LogClient as _, LogInput as LokiInput, LogQueryClient as _, Severity as LokiSeverity,
    WaitOptions as LokiWait,
};
use grow_grafana_loki::{LokiClient, LokiConfig, DEFAULT_ALLOWED_LABELS};
use grow_grafana_tempo::tracing::{TraceQueryClient as _, WaitForTraceOptions as TempoWait};
use grow_grafana_tempo::TempoClient;
use grow_jaeger::tracing::WaitForTraceOptions as JaegerWait;
use grow_jaeger::JaegerClient;
use grow_openbao::{OpenBaoClient, OpenBaoConfig};
use grow_openobserve::logging::{
    LogClient as _, LogInput as OoInput, LogQueryClient as _, Severity as OoSeverity,
    WaitOptions as OoWait,
};
use grow_openobserve::{LogClientOptions as OoLogOptions, OpenObserveClient, OpenObserveConfig};
use grow_opentelemetry_collector::opentelemetry::trace::TraceContextExt as _;
use grow_opentelemetry_collector::opentelemetry::KeyValue;
use grow_opentelemetry_collector::tracing::{
    start_span, Protocol, SamplerKind, SpanOptions, TracingConfig,
};

use scenario::*;

/// Bounds the whole run: setup, emitting and the four parallel 90 s waits.
const OVERALL_TIMEOUT: Duration = Duration::from_secs(240);
/// Bounds flushing and shutting down tracing and the log clients.
const FLUSH_TIMEOUT: Duration = Duration::from_secs(30);

#[tokio::main(flavor = "multi_thread", worker_threads = 2)]
async fn main() -> ExitCode {
    let mut res = ScenarioResult {
        versions: parse_versions(option_env!("SCENARIO_PKG_VERSIONS").unwrap_or("")),
        ..Default::default()
    };
    let loaded = load_settings(
        |k: &str| std::env::var(k).ok(),
        |p: &str| std::fs::read_to_string(p),
    );
    let (settings, err) = match loaded {
        Ok(s) => (s, None),
        Err(failed) => {
            let (s, e) = *failed;
            (s, Some(e))
        }
    };
    let secrets = settings.secrets();
    res.lang = settings.lang.clone();
    res.run_id = settings.run_id.clone();
    if let Some(e) = err {
        res.add_error("settings", e, &secrets);
    } else if tokio::time::timeout(OVERALL_TIMEOUT, run(&settings, &mut res, &secrets))
        .await
        .is_err()
    {
        res.add_error(
            "scenario",
            format!("did not finish within {OVERALL_TIMEOUT:?}"),
            &secrets,
        );
    }
    println!("{}", res.line(&secrets));
    if res.ok {
        ExitCode::SUCCESS
    } else {
        ExitCode::FAILURE
    }
}

/// Writes a diagnostic line (never secrets) to stderr; stdout carries only the result.
fn note(secrets: &[String], text: String) {
    eprintln!("{}", scrub(&text, secrets));
}

async fn run(s: &Settings, res: &mut ScenarioResult, secrets: &[String]) {
    // 1. Configuration from OpenBao (KV v2, mount "secret").
    let cfg = match read_config(s).await {
        Ok(c) => c,
        Err(e) => return res.add_error("openbao", e, secrets),
    };
    res.checks.openbao_config = true;
    let service = cfg.service_name(&s.lang);
    res.service_name = service.clone();
    note(
        secrets,
        format!(
            "[{}] config read from OpenBao: service={service} stream={}",
            s.lang, cfg.log_stream
        ),
    );

    // 2. Tracing through the collector (OTLP http/protobuf, always_on).
    let tracing = match grow_opentelemetry_collector::init_tracing(
        TracingConfig::new(service.clone())
            .with_endpoint(s.collector_url.clone())
            .with_protocol(Protocol::HttpProtobuf)
            .with_sampler(SamplerKind::AlwaysOn, 1.0)
            .with_resource_attribute("scenario.run", s.run_id.clone())
            .with_resource_attribute("scenario.lang", s.lang.clone()),
    ) {
        Ok(h) => h,
        Err(e) => return res.add_error("opentelemetry-collector initTracing", e, secrets),
    };

    // 3. Log clients: OpenObserve (stream from OpenBao) and Loki (run label).
    let oo = match openobserve_client(s, &cfg) {
        Ok(c) => c,
        Err(e) => {
            let _ = tracing.shutdown().await;
            return res.add_error("openobserve client", e, secrets);
        }
    };
    let oo_logs = match oo.log_client(
        OoLogOptions::default()
            .stream(cfg.log_stream.clone())
            .resource_attribute("service.name", service.clone()),
    ) {
        Ok(c) => c,
        Err(e) => {
            let _ = tracing.shutdown().await;
            oo.close().await;
            return res.add_error("openobserve logClient", e, secrets);
        }
    };
    let lk = match loki_client(s) {
        Ok(c) => c,
        Err(e) => {
            let _ = tracing.shutdown().await;
            oo.close().await;
            return res.add_error("grafana-loki client", e, secrets);
        }
    };
    let lk_logs = match lk.new_log_client(
        grow_grafana_loki::LogClientOptions::default()
            .resource_attribute("service.name", service.clone())
            .resource_attribute("scenario_run", s.run_id.clone()),
    ) {
        Ok(c) => c,
        Err(e) => {
            let _ = tracing.shutdown().await;
            oo.close().await;
            lk.close().await;
            return res.add_error("grafana-loki logClient", e, secrets);
        }
    };

    // 4. Root span with child span; the child sends the log line to both clients.
    let tracer = tracing.tracer("cross-service-scenario", None);
    let root_cx = start_span(
        ROOT_SPAN,
        SpanOptions::default()
            .tracer(tracer.clone())
            .attribute(KeyValue::new("scenario.run", s.run_id.clone()))
            .attribute(KeyValue::new("scenario.lang", s.lang.clone())),
    );
    let trace_id = root_cx.span().span_context().trace_id().to_string();
    res.trace_id = trace_id.clone();
    let child_cx = start_span(
        CHILD_SPAN,
        SpanOptions::default()
            .tracer(tracer)
            .parent(root_cx.clone()),
    );
    let span_id = child_cx.span().span_context().span_id().to_string();
    let msg = cfg.message(&s.run_id);
    oo_logs.send(
        OoInput::new(msg.clone())
            .severity(OoSeverity::Info)
            .attribute("run", s.run_id.clone())
            .attribute("lang", s.lang.clone())
            .trace(trace_id.clone(), span_id.clone())
            .into(),
    );
    lk_logs.send(
        LokiInput::new(msg.clone())
            .severity(LokiSeverity::Info)
            .attribute("run", s.run_id.clone())
            .attribute("lang", s.lang.clone())
            .trace(trace_id.clone(), span_id.clone())
            .into(),
    );
    child_cx.span().end();
    root_cx.span().end();
    note(
        secrets,
        format!("[{}] emitted trace {trace_id} and log {msg:?}", s.lang),
    );

    // 5. Flush and shut down tracing, flush and close both log clients.
    if let Err(e) = tracing.force_flush(Some(FLUSH_TIMEOUT)).await {
        res.add_error("opentelemetry-collector forceFlush", e, secrets);
    }
    if let Err(e) = tracing.shutdown().await {
        res.add_error("opentelemetry-collector shutdown", e, secrets);
    }
    if let Err(e) = oo_logs.flush(Some(FLUSH_TIMEOUT)).await {
        res.add_error("openobserve flush", e, secrets);
    }
    if let Err(e) = oo_logs.close().await {
        res.add_error("openobserve close", e, secrets);
    }
    if let Err(e) = lk_logs.flush(Some(FLUSH_TIMEOUT)).await {
        res.add_error("grafana-loki flush", e, secrets);
    }
    if let Err(e) = lk_logs.close().await {
        res.add_error("grafana-loki close", e, secrets);
    }

    // 6. Read everything back, the four waits in parallel.
    verify(s, res, secrets, &oo, &lk, &cfg, &trace_id).await;
    oo.close().await;
    lk.close().await;
}

async fn read_config(s: &Settings) -> Result<ScenarioConfig, String> {
    let config = OpenBaoConfig::builder()
        .url(s.openbao_url.clone())
        .token(s.openbao_token.clone())
        .kv_mount(CONFIG_MOUNT)
        .kv_version(2)
        .build_from_env()
        .map_err(|e| e.to_string())?;
    let client = OpenBaoClient::new(config).map_err(|e| e.to_string())?;
    let read = client.kv_v2().read(CONFIG_PATH, None).await;
    client.close().await;
    let secret = read.map_err(|e| e.to_string())?;
    parse_scenario_config(&secret.data)
}

fn openobserve_client(
    s: &Settings,
    cfg: &ScenarioConfig,
) -> grow_openobserve::Result<OpenObserveClient> {
    let config = OpenObserveConfig::builder()
        .url(s.openobserve.url.clone())
        .org(s.openobserve.org.clone())
        .user(s.openobserve.username.clone())
        .password(s.openobserve.password.clone())
        .stream(cfg.log_stream.clone())
        .build_from_env()?;
    OpenObserveClient::new(config)
}

fn loki_client(s: &Settings) -> grow_grafana_loki::Result<LokiClient> {
    let config = LokiConfig::builder()
        .url(s.loki_url.clone())
        .allowed_labels(loki_allowed_labels(DEFAULT_ALLOWED_LABELS))
        .build_from_env()?;
    LokiClient::new(config)
}

async fn verify(
    s: &Settings,
    res: &mut ScenarioResult,
    secrets: &[String],
    oo: &OpenObserveClient,
    lk: &LokiClient,
    cfg: &ScenarioConfig,
    trace_id: &str,
) {
    let run = s.run_id.clone();
    let oo_wait = async {
        let run = run.clone();
        let query = oo
            .log_query(Some(&cfg.log_stream))
            .map_err(|e| e.to_string())?;
        query
            .wait_for_log(
                &run.clone(),
                OoWait::default()
                    .timeout(WAIT_TIMEOUT)
                    .interval(WAIT_INTERVAL)
                    .predicate(move |r| r.body.contains(&run)),
            )
            .await
            .map_err(|e| e.to_string())
    };
    let lk_wait = async {
        let run = run.clone();
        lk.log_query()
            .wait_for_log(
                &loki_selector(&run),
                LokiWait::default()
                    .timeout(WAIT_TIMEOUT)
                    .interval(WAIT_INTERVAL)
                    .predicate(move |r| r.body.contains(&run)),
            )
            .await
            .map_err(|e| e.to_string())
    };
    let jaeger_wait = wait_jaeger(trace_id);
    let tempo_wait = wait_tempo(trace_id);
    let (oo_rec, lk_rec, jaeger, tempo) = tokio::join!(oo_wait, lk_wait, jaeger_wait, tempo_wait);

    let oo_trace = match oo_rec {
        Ok(r) => {
            res.checks.openobserve_log = true;
            r.trace_id.unwrap_or_default()
        }
        Err(e) => {
            res.add_error("openobserve waitForLog", e, secrets);
            String::new()
        }
    };
    let lk_trace = match lk_rec {
        Ok(r) => {
            res.checks.loki_log = true;
            r.trace_id.unwrap_or_default()
        }
        Err(e) => {
            res.add_error("grafana-loki waitForLog", e, secrets);
            String::new()
        }
    };
    let jaeger = match jaeger {
        Ok(v) => {
            res.checks.jaeger_trace = true;
            Some(v)
        }
        Err(e) => {
            res.add_error("jaeger waitForTrace", e, secrets);
            None
        }
    };
    let tempo = match tempo {
        Ok(v) => {
            res.checks.tempo_trace = true;
            Some(v)
        }
        Err(e) => {
            res.add_error("grafana-tempo waitForTrace", e, secrets);
            None
        }
    };
    res.checks.log_trace_correlation = correlated(
        trace_id,
        &oo_trace,
        &lk_trace,
        jaeger.as_ref(),
        tempo.as_ref(),
    );
    if !res.checks.log_trace_correlation {
        let mut detail = format!("emitted={trace_id} openobserve={oo_trace} loki={lk_trace}");
        if let Some(j) = &jaeger {
            detail.push_str(&format!(" jaeger={} spans={:?}", j.trace_id, j.span_names));
        }
        if let Some(t) = &tempo {
            detail.push_str(&format!(" tempo={} spans={:?}", t.trace_id, t.span_names));
        }
        res.add_error(
            "logTraceCorrelation",
            format!("trace ids or span names do not match ({detail})"),
            secrets,
        );
    }
}

async fn wait_jaeger(trace_id: &str) -> Result<TraceView, String> {
    if trace_id.is_empty() {
        return Err("no trace id was emitted".into());
    }
    let client = JaegerClient::from_env().map_err(|e| e.to_string())?;
    let opts = JaegerWait {
        timeout: WAIT_TIMEOUT,
        interval: WAIT_INTERVAL,
        min_spans: 2,
    };
    let got = client.query().wait_for_trace(trace_id, opts).await;
    client.close().await;
    let trace = got.map_err(|e| e.to_string())?;
    Ok(TraceView {
        trace_id: trace.trace_id.clone(),
        span_names: trace.spans.iter().map(|s| s.name.clone()).collect(),
    })
}

async fn wait_tempo(trace_id: &str) -> Result<TraceView, String> {
    if trace_id.is_empty() {
        return Err("no trace id was emitted".into());
    }
    let client = TempoClient::from_env().map_err(|e| e.to_string())?;
    let opts = TempoWait {
        timeout: WAIT_TIMEOUT,
        interval: WAIT_INTERVAL,
        min_spans: 2,
    };
    let got = client.query().wait_for_trace(trace_id, opts).await;
    client.close().await;
    let trace = got.map_err(|e| e.to_string())?;
    Ok(TraceView {
        trace_id: trace.trace_id.clone(),
        span_names: trace.spans.iter().map(|s| s.name.clone()).collect(),
    })
}
