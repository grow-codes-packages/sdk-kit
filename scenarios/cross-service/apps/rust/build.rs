//! Embeds the resolved versions of the six Grow SDK crates (read from Cargo.lock) as
//! `SCENARIO_PKG_VERSIONS="openbao=0.2.0,openobserve=0.2.0,..."`, so SCENARIO_RESULT reports
//! the versions that were actually linked.

use std::path::PathBuf;

const KEYS: [&str; 6] = [
    "openbao",
    "openobserve",
    "grafana-loki",
    "opentelemetry-collector",
    "jaeger",
    "grafana-tempo",
];

fn main() {
    let dir = PathBuf::from(std::env::var("CARGO_MANIFEST_DIR").unwrap_or_else(|_| ".".into()));
    let lock = dir.join("Cargo.lock");
    println!("cargo:rerun-if-changed={}", lock.display());
    let text = std::fs::read_to_string(&lock).unwrap_or_default();
    let mut found: Vec<(String, String)> = Vec::new();
    let mut name: Option<String> = None;
    for line in text.lines() {
        let line = line.trim();
        if line == "[[package]]" {
            name = None;
        } else if let Some(v) = line.strip_prefix("name = ") {
            name = Some(v.trim_matches('"').to_owned());
        } else if let Some(v) = line.strip_prefix("version = ") {
            if let Some(key) = name.as_deref().and_then(|n| n.strip_prefix("grow-")) {
                if KEYS.contains(&key) {
                    found.push((key.to_owned(), v.trim_matches('"').to_owned()));
                }
            }
        }
    }
    let joined: Vec<String> = found.iter().map(|(k, v)| format!("{k}={v}")).collect();
    println!("cargo:rustc-env=SCENARIO_PKG_VERSIONS={}", joined.join(","));
}
