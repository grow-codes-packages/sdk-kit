//! Pure helpers of the cross-service scenario app: settings, the `SCENARIO_RESULT` document,
//! the correlation rule and secret scrubbing. No network I/O, so all of it is unit tested.

use std::collections::{BTreeMap, HashSet};
use std::time::Duration;

use serde::Serialize;

/// Root span name (every language emits the same two spans).
pub const ROOT_SPAN: &str = "cross-service-scenario";
/// Child span name.
pub const CHILD_SPAN: &str = "emit-logs";
/// KV v2 mount and path of the scenario config seeded by the bootstrap service.
pub const CONFIG_MOUNT: &str = "secret";
/// KV path inside [`CONFIG_MOUNT`].
pub const CONFIG_PATH: &str = "cross-service/config";
/// Where compose mounts the bootstrap volume (read-only).
pub const DEFAULT_BOOTSTRAP_ENV: &str = "/bootstrap/env";
/// Timeout of every waitFor* call.
pub const WAIT_TIMEOUT: Duration = Duration::from_secs(90);
/// Poll interval of every waitFor* call.
pub const WAIT_INTERVAL: Duration = Duration::from_secs(2);
/// Prefix of the one stdout line run.sh collects.
pub const RESULT_PREFIX: &str = "SCENARIO_RESULT ";
/// The six package keys, in the order of the result's `versions` object.
#[cfg(test)]
pub const PACKAGE_KEYS: [&str; 6] = [
    "openbao",
    "openobserve",
    "grafana-loki",
    "opentelemetry-collector",
    "jaeger",
    "grafana-tempo",
];

/// OpenObserve endpoint and basic-auth credentials.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct OpenObserveSettings {
    pub url: String,
    pub org: String,
    pub username: String,
    pub password: String,
}

/// Everything the app reads from its environment and the bootstrap env file.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Settings {
    pub lang: String,
    pub run_id: String,
    pub openbao_url: String,
    pub openbao_token: String,
    pub openobserve: OpenObserveSettings,
    pub loki_url: String,
    pub collector_url: String,
    pub jaeger_url: String,
    pub tempo_url: String,
    pub bootstrap_path: String,
}

impl Settings {
    /// Credential values that must never appear in output.
    pub fn secrets(&self) -> Vec<String> {
        vec![
            self.openbao_token.clone(),
            self.openobserve.password.clone(),
        ]
    }
}

/// The document stored in OpenBao at `secret/cross-service/config`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ScenarioConfig {
    pub service_name_prefix: String,
    pub log_stream: String,
    pub greeting: String,
}

impl ScenarioConfig {
    /// `<service_name_prefix>-<lang>`.
    pub fn service_name(&self, lang: &str) -> String {
        format!("{}-{lang}", self.service_name_prefix)
    }

    /// The log line `<greeting> <runId>`.
    pub fn message(&self, run_id: &str) -> String {
        format!("{} {run_id}", self.greeting)
    }
}

/// `versions` of the result (fixed key order).
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize)]
pub struct Versions {
    pub openbao: String,
    pub openobserve: String,
    #[serde(rename = "grafana-loki")]
    pub grafana_loki: String,
    #[serde(rename = "opentelemetry-collector")]
    pub opentelemetry_collector: String,
    pub jaeger: String,
    #[serde(rename = "grafana-tempo")]
    pub grafana_tempo: String,
}

/// `checks` of the result.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct Checks {
    pub openbao_config: bool,
    pub openobserve_log: bool,
    pub loki_log: bool,
    pub jaeger_trace: bool,
    pub tempo_trace: bool,
    pub log_trace_correlation: bool,
}

impl Checks {
    /// Whether every check passed.
    pub fn all(&self) -> bool {
        self.openbao_config
            && self.openobserve_log
            && self.loki_log
            && self.jaeger_trace
            && self.tempo_trace
            && self.log_trace_correlation
    }
}

/// The `SCENARIO_RESULT` document.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct ScenarioResult {
    pub lang: String,
    pub run_id: String,
    pub service_name: String,
    pub trace_id: String,
    pub versions: Versions,
    pub checks: Checks,
    pub errors: Vec<String>,
    pub ok: bool,
}

impl ScenarioResult {
    /// Records a failure of `step`; secrets are scrubbed before the text is stored.
    pub fn add_error(&mut self, step: &str, err: impl std::fmt::Display, secrets: &[String]) {
        self.errors.push(scrub(&format!("{step}: {err}"), secrets));
    }

    /// Sets `ok`: every check passed and nothing failed.
    pub fn finish(&mut self) {
        self.ok = self.checks.all() && self.errors.is_empty();
    }

    /// The single stdout line (computes `ok` and scrubs secrets once more).
    pub fn line(&mut self, secrets: &[String]) -> String {
        self.finish();
        let json = serde_json::to_string(self)
            .unwrap_or_else(|_| r#"{"ok":false,"errors":["result encoding failed"]}"#.to_owned());
        format!("{RESULT_PREFIX}{}", scrub(&json, secrets))
    }
}

/// Replaces every secret value of at least 4 characters in `text` with `[REDACTED]`
/// (longest first, so a secret containing another one is replaced whole).
pub fn scrub(text: &str, secrets: &[String]) -> String {
    let mut sorted: Vec<&String> = secrets.iter().filter(|s| s.len() >= 4).collect();
    sorted.sort_by_key(|s| std::cmp::Reverse(s.len()));
    let mut out = text.to_owned();
    for s in sorted {
        out = out.replace(s.as_str(), "[REDACTED]");
    }
    out
}

/// Parses `KEY=value` lines (blank lines and `#` comments skipped, optional `export ` prefix and
/// matching surrounding quotes removed).
pub fn parse_env_file(text: &str) -> Result<BTreeMap<String, String>, String> {
    let mut out = BTreeMap::new();
    for (i, raw) in text.lines().enumerate() {
        let line = raw.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        let line = line.strip_prefix("export ").unwrap_or(line);
        let Some((key, value)) = line.split_once('=') else {
            return Err(format!("line {} is not KEY=value", i + 1));
        };
        let key = key.trim();
        if key.is_empty() {
            return Err(format!("line {} is not KEY=value", i + 1));
        }
        let mut value = value.trim();
        let bytes = value.as_bytes();
        if bytes.len() >= 2
            && (bytes[0] == b'"' || bytes[0] == b'\'')
            && bytes[bytes.len() - 1] == bytes[0]
        {
            value = &value[1..value.len() - 1];
        }
        out.insert(key.to_owned(), value.to_owned());
    }
    Ok(out)
}

/// Whether `id` is 12 lower-case hex characters.
pub fn valid_run_id(id: &str) -> bool {
    id.len() == 12
        && id
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

/// Builds the settings from `getenv` (process environment) and the bootstrap env file read
/// with `read_file`. Process environment values win over the bootstrap file. On error the
/// partially filled settings are returned too (lang and run id for the result), boxed.
pub fn load_settings(
    getenv: impl Fn(&str) -> Option<String>,
    read_file: impl Fn(&str) -> std::io::Result<String>,
) -> Result<Settings, Box<(Settings, String)>> {
    let get = |k: &str| getenv(k).unwrap_or_default();
    let mut s = Settings {
        lang: get("SCENARIO_LANG").trim().to_owned(),
        run_id: get("SCENARIO_RUN_ID").trim().to_owned(),
        openbao_url: get("GROW_OPENBAO_URL"),
        loki_url: get("GROW_GRAFANA_LOKI_URL"),
        collector_url: get("GROW_OPENTELEMETRY_COLLECTOR_URL"),
        jaeger_url: get("GROW_JAEGER_URL"),
        tempo_url: get("GROW_GRAFANA_TEMPO_URL"),
        bootstrap_path: get("GROW_BOOTSTRAP_ENV"),
        openobserve: OpenObserveSettings {
            url: get("GROW_OPENOBSERVE_URL"),
            org: get("GROW_OPENOBSERVE_ORG"),
            ..Default::default()
        },
        ..Default::default()
    };
    if s.lang.is_empty() {
        s.lang = "rust".into();
    }
    if s.bootstrap_path.is_empty() {
        s.bootstrap_path = DEFAULT_BOOTSTRAP_ENV.into();
    }
    if s.openobserve.org.is_empty() {
        s.openobserve.org = "default".into();
    }
    if !valid_run_id(&s.run_id) {
        let msg = format!(
            "SCENARIO_RUN_ID must be 12 lower-case hex characters, got {:?}",
            s.run_id
        );
        return Err(Box::new((s, msg)));
    }
    let text = match read_file(&s.bootstrap_path) {
        Ok(t) => t,
        Err(e) => {
            let msg = format!("read bootstrap env {}: {e}", s.bootstrap_path);
            return Err(Box::new((s, msg)));
        }
    };
    let boot = match parse_env_file(&text) {
        Ok(b) => b,
        Err(e) => {
            let msg = format!("parse bootstrap env {}: {e}", s.bootstrap_path);
            return Err(Box::new((s, msg)));
        }
    };
    let pick = |k: &str| {
        getenv(k)
            .filter(|v| !v.is_empty())
            .or_else(|| boot.get(k).cloned())
            .unwrap_or_default()
    };
    s.openbao_token = pick("GROW_OPENBAO_TOKEN");
    s.openobserve.username = pick("GROW_OPENOBSERVE_USERNAME");
    s.openobserve.password = pick("GROW_OPENOBSERVE_PASSWORD");
    let missing: Vec<&str> = [
        ("GROW_OPENBAO_URL", &s.openbao_url),
        ("GROW_OPENBAO_TOKEN", &s.openbao_token),
        ("GROW_OPENOBSERVE_URL", &s.openobserve.url),
        ("GROW_OPENOBSERVE_USERNAME", &s.openobserve.username),
        ("GROW_OPENOBSERVE_PASSWORD", &s.openobserve.password),
        ("GROW_GRAFANA_LOKI_URL", &s.loki_url),
        ("GROW_OPENTELEMETRY_COLLECTOR_URL", &s.collector_url),
        ("GROW_JAEGER_URL", &s.jaeger_url),
        ("GROW_GRAFANA_TEMPO_URL", &s.tempo_url),
    ]
    .into_iter()
    .filter(|(_, v)| v.trim().is_empty())
    .map(|(k, _)| k)
    .collect();
    if !missing.is_empty() {
        let msg = format!("missing settings: {}", missing.join(", "));
        return Err(Box::new((s, msg)));
    }
    Ok(s)
}

/// Validates the OpenBao document: all three fields are required non-empty strings.
pub fn parse_scenario_config(
    data: &serde_json::Map<String, serde_json::Value>,
) -> Result<ScenarioConfig, String> {
    let mut errors = Vec::new();
    let mut get = |key: &str| match data.get(key) {
        None => {
            errors.push(format!("field {key:?} is missing"));
            String::new()
        }
        Some(serde_json::Value::String(s)) if !s.trim().is_empty() => s.clone(),
        Some(_) => {
            errors.push(format!("field {key:?} must be a non-empty string"));
            String::new()
        }
    };
    let config = ScenarioConfig {
        service_name_prefix: get("service_name_prefix"),
        log_stream: get("log_stream"),
        greeting: get("greeting"),
    };
    if errors.is_empty() {
        Ok(config)
    } else {
        Err(errors.join("; "))
    }
}

/// The part of a stored trace the checks need (Jaeger and Tempo both map to it).
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct TraceView {
    pub trace_id: String,
    pub span_names: Vec<String>,
}

impl TraceView {
    /// Whether the trace contains every name in `names`.
    pub fn has_spans(&self, names: &[&str]) -> bool {
        let seen: HashSet<&str> = self.span_names.iter().map(String::as_str).collect();
        names.iter().all(|n| seen.contains(n))
    }
}

/// The `logTraceCorrelation` rule: both log records' trace ids equal the emitted trace id,
/// which equals both stored traces' ids, and both traces hold both span names. Ids compare
/// case-insensitively; an empty emitted id never correlates.
pub fn correlated(
    emitted: &str,
    openobserve_log: &str,
    loki_log: &str,
    jaeger: Option<&TraceView>,
    tempo: Option<&TraceView>,
) -> bool {
    let want = emitted.trim().to_ascii_lowercase();
    let (Some(jaeger), Some(tempo)) = (jaeger, tempo) else {
        return false;
    };
    if want.is_empty() {
        return false;
    }
    let ids = [
        openobserve_log,
        loki_log,
        jaeger.trace_id.as_str(),
        tempo.trace_id.as_str(),
    ];
    ids.iter().all(|id| id.trim().to_ascii_lowercase() == want)
        && jaeger.has_spans(&[ROOT_SPAN, CHILD_SPAN])
        && tempo.has_spans(&[ROOT_SPAN, CHILD_SPAN])
}

/// Parses the `key=version,...` list the build script embeds (from Cargo.lock).
pub fn parse_versions(embedded: &str) -> Versions {
    let mut found = BTreeMap::new();
    for item in embedded.split(',') {
        if let Some((k, v)) = item.split_once('=') {
            found.insert(k.trim().to_owned(), v.trim().to_owned());
        }
    }
    let get = |k: &str| found.get(k).cloned().unwrap_or_default();
    Versions {
        openbao: get("openbao"),
        openobserve: get("openobserve"),
        grafana_loki: get("grafana-loki"),
        opentelemetry_collector: get("opentelemetry-collector"),
        jaeger: get("jaeger"),
        grafana_tempo: get("grafana-tempo"),
    }
}

/// The LogQL stream selector of one run.
pub fn loki_selector(run_id: &str) -> String {
    format!("{{scenario_run=\"{run_id}\"}}")
}

/// The default Loki label allowlist plus `scenario_run`, so the run label is an index label.
pub fn loki_allowed_labels(defaults: &[&str]) -> Vec<String> {
    let mut out: Vec<String> = defaults.iter().map(|s| (*s).to_owned()).collect();
    if !out.iter().any(|l| l == "scenario_run") {
        out.push("scenario_run".into());
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashMap;

    const BOOT: &str = "# written by bootstrap\nexport GROW_OPENBAO_TOKEN=\"root-token-1234\"\n\nGROW_OPENOBSERVE_USERNAME=admin@x.local\nGROW_OPENOBSERVE_PASSWORD='Gw1-pass-word'\n";

    fn base_env() -> HashMap<String, String> {
        [
            ("SCENARIO_LANG", "rust"),
            ("SCENARIO_RUN_ID", "0123456789ab"),
            ("GROW_OPENBAO_URL", "http://openbao:8200"),
            ("GROW_OPENOBSERVE_URL", "http://openobserve:5080"),
            ("GROW_GRAFANA_LOKI_URL", "http://loki:3100"),
            (
                "GROW_OPENTELEMETRY_COLLECTOR_URL",
                "http://otel-collector:4318",
            ),
            ("GROW_JAEGER_URL", "http://jaeger:16686"),
            ("GROW_GRAFANA_TEMPO_URL", "http://tempo:3200"),
        ]
        .into_iter()
        .map(|(k, v)| (k.to_owned(), v.to_owned()))
        .collect()
    }

    fn getter(env: &HashMap<String, String>) -> impl Fn(&str) -> Option<String> + '_ {
        move |k| env.get(k).cloned()
    }

    fn boot_reader(path: &str) -> std::io::Result<String> {
        assert_eq!(path, DEFAULT_BOOTSTRAP_ENV);
        Ok(BOOT.to_owned())
    }

    #[test]
    fn parses_env_file() {
        let m = parse_env_file(BOOT).unwrap();
        assert_eq!(m.len(), 3);
        assert_eq!(m["GROW_OPENBAO_TOKEN"], "root-token-1234");
        assert_eq!(m["GROW_OPENOBSERVE_USERNAME"], "admin@x.local");
        assert_eq!(m["GROW_OPENOBSERVE_PASSWORD"], "Gw1-pass-word");
        assert!(parse_env_file("no equals\n").is_err());
        assert!(parse_env_file("=value\n").is_err());
    }

    #[test]
    fn loads_settings() {
        let env = base_env();
        let s = load_settings(getter(&env), boot_reader).unwrap();
        assert_eq!(s.openbao_token, "root-token-1234");
        assert_eq!(s.openobserve.username, "admin@x.local");
        assert_eq!(s.openobserve.password, "Gw1-pass-word");
        assert_eq!(s.openobserve.org, "default");
        assert_eq!(s.lang, "rust");
        assert_eq!(
            s.secrets(),
            vec!["root-token-1234".to_owned(), "Gw1-pass-word".to_owned()]
        );

        let mut env = base_env();
        env.insert("GROW_OPENBAO_TOKEN".into(), "from-process-env".into());
        env.insert("GROW_BOOTSTRAP_ENV".into(), "/elsewhere".into());
        env.remove("SCENARIO_LANG");
        let s = load_settings(getter(&env), |p| {
            assert_eq!(p, "/elsewhere");
            Ok(BOOT.to_owned())
        })
        .unwrap();
        assert_eq!(s.openbao_token, "from-process-env");
        assert_eq!(s.lang, "rust");
    }

    #[test]
    fn settings_errors() {
        let mut env = base_env();
        env.insert("SCENARIO_RUN_ID".into(), "XYZ".into());
        let (s, e) = *load_settings(getter(&env), boot_reader).unwrap_err();
        assert!(e.contains("SCENARIO_RUN_ID"), "{e}");
        assert_eq!(s.run_id, "XYZ");

        let env = base_env();
        let (_, e) = *load_settings(getter(&env), |_| {
            Err(std::io::Error::new(std::io::ErrorKind::NotFound, "nope"))
        })
        .unwrap_err();
        assert!(e.contains("read bootstrap env"), "{e}");
        let (_, e) = *load_settings(getter(&env), |_| Ok("bad line".into())).unwrap_err();
        assert!(e.contains("parse bootstrap env"), "{e}");

        let mut env = base_env();
        env.remove("GROW_JAEGER_URL");
        let (_, e) =
            *load_settings(getter(&env), |_| Ok("GROW_OPENBAO_TOKEN=abcd\n".into())).unwrap_err();
        assert!(
            e.contains("GROW_JAEGER_URL") && e.contains("GROW_OPENOBSERVE_PASSWORD"),
            "{e}"
        );
    }

    #[test]
    fn run_id_rule() {
        assert!(valid_run_id("0123456789ab"));
        assert!(!valid_run_id("0123456789AB"));
        assert!(!valid_run_id("0123456789a"));
        assert!(!valid_run_id("0123456789abg"));
    }

    #[test]
    fn parses_scenario_config() {
        let data: serde_json::Map<String, serde_json::Value> = serde_json::from_str(
            r#"{"service_name_prefix":"cross-service","log_stream":"cross_service","greeting":"hello-from-openbao"}"#,
        )
        .unwrap();
        let c = parse_scenario_config(&data).unwrap();
        assert_eq!(c.service_name("rust"), "cross-service-rust");
        assert_eq!(c.message("0123456789ab"), "hello-from-openbao 0123456789ab");
        assert_eq!(c.log_stream, "cross_service");

        let bad: serde_json::Map<String, serde_json::Value> =
            serde_json::from_str(r#"{"service_name_prefix":3,"greeting":" "}"#).unwrap();
        let e = parse_scenario_config(&bad).unwrap_err();
        for f in ["service_name_prefix", "log_stream", "greeting"] {
            assert!(e.contains(f), "{e} does not name {f}");
        }
    }

    #[test]
    fn correlation_rule() {
        let id = "4bf92f3577b34da6a3ce929d0e0e4736";
        let other = "00000000000000000000000000000001";
        let full = TraceView {
            trace_id: id.into(),
            span_names: vec![CHILD_SPAN.into(), ROOT_SPAN.into()],
        };
        assert!(correlated(
            id,
            id,
            &id.to_uppercase(),
            Some(&full),
            Some(&full)
        ));
        assert!(!correlated("", "", "", Some(&full), Some(&full)));
        assert!(!correlated(id, other, id, Some(&full), Some(&full)));
        assert!(!correlated(id, id, "", Some(&full), Some(&full)));
        assert!(!correlated(id, id, id, None, Some(&full)));
        let wrong_id = TraceView {
            trace_id: other.into(),
            ..full.clone()
        };
        assert!(!correlated(id, id, id, Some(&full), Some(&wrong_id)));
        let one_span = TraceView {
            trace_id: id.into(),
            span_names: vec![ROOT_SPAN.into()],
        };
        assert!(!correlated(id, id, id, Some(&full), Some(&one_span)));
    }

    #[test]
    fn result_line() {
        let mut r = ScenarioResult {
            lang: "rust".into(),
            run_id: "0123456789ab".into(),
            checks: Checks {
                openbao_config: true,
                openobserve_log: true,
                loki_log: true,
                jaeger_trace: true,
                tempo_trace: true,
                log_trace_correlation: true,
            },
            ..Default::default()
        };
        let line = r.line(&[]);
        assert!(line.starts_with(RESULT_PREFIX) && !line.contains('\n'));
        let doc: serde_json::Value =
            serde_json::from_str(line.strip_prefix(RESULT_PREFIX).unwrap()).unwrap();
        assert_eq!(doc["ok"], true);
        assert_eq!(doc["errors"], serde_json::json!([]));
        for k in [
            "lang",
            "runId",
            "serviceName",
            "traceId",
            "versions",
            "checks",
            "errors",
            "ok",
        ] {
            assert!(doc.get(k).is_some(), "missing {k}");
        }
        for k in PACKAGE_KEYS {
            assert!(doc["versions"].get(k).is_some(), "versions missing {k}");
        }
        for k in [
            "openbaoConfig",
            "openobserveLog",
            "lokiLog",
            "jaegerTrace",
            "tempoTrace",
            "logTraceCorrelation",
        ] {
            assert_eq!(doc["checks"][k], true, "{k}");
        }

        let secrets = vec!["s3cr3t-token".to_owned(), String::new()];
        r.add_error("openbao", "denied for s3cr3t-token", &secrets);
        let line = r.line(&secrets);
        assert!(!line.contains("s3cr3t-token") && line.contains("[REDACTED]"));
        assert!(line.contains(r#""ok":false"#));
    }

    #[test]
    fn scrub_longest_first() {
        let secrets = vec!["abcd".to_owned(), "abcdefgh".to_owned(), "abc".to_owned()];
        assert_eq!(
            scrub("abcdefgh abcd abc", &secrets),
            "[REDACTED] [REDACTED] abc"
        );
    }

    #[test]
    fn versions_and_loki_helpers() {
        let v = parse_versions("openbao=0.2.0,openobserve=0.2.1,grafana-loki=0.2.0,opentelemetry-collector=1.0.0,jaeger=0.2.0,grafana-tempo=0.2.0,junk");
        assert_eq!(v.openobserve, "0.2.1");
        assert_eq!(v.opentelemetry_collector, "1.0.0");
        assert_eq!(v.grafana_tempo, "0.2.0");
        assert_eq!(parse_versions(""), Versions::default());
        assert_eq!(
            loki_selector("0123456789ab"),
            r#"{scenario_run="0123456789ab"}"#
        );
        let labels = loki_allowed_labels(&["service_name", "level"]);
        assert_eq!(labels, vec!["service_name", "level", "scenario_run"]);
        assert_eq!(loki_allowed_labels(&["scenario_run"]).len(), 1);
        let mut c = Checks::default();
        assert!(!c.all());
        c.log_trace_correlation = true;
        assert!(!c.all());
    }
}
