package main

// Pure helpers of the cross-service scenario app: configuration, the SCENARIO_RESULT
// document, trace checks and secret scrubbing. No network I/O here, so everything is
// unit tested in scenario_test.go.

import (
	"bufio"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"regexp"
	"runtime/debug"
	"sort"
	"strings"
	"time"
)

const (
	// RootSpanName and ChildSpanName are the two spans every language emits.
	RootSpanName  = "cross-service-scenario"
	ChildSpanName = "emit-logs"

	// ConfigPath is the KV v2 path (mount "secret") seeded by the bootstrap service.
	ConfigMount = "secret"
	ConfigPath  = "cross-service/config"

	// DefaultBootstrapEnv is where compose mounts the bootstrap volume (read-only).
	DefaultBootstrapEnv = "/bootstrap/env"

	// WaitTimeout and WaitInterval bound every waitFor* call (contract: 90 s / 2 s).
	WaitTimeout  = 90 * time.Second
	WaitInterval = 2 * time.Second

	// ResultPrefix starts the one stdout line run.sh collects.
	ResultPrefix = "SCENARIO_RESULT "

	modulePrefix = "github.com/grow-codes-packages/"
	moduleSuffix = "/go"
)

// PackageKeys are the six service packages in the order of the result's versions object.
var PackageKeys = []string{
	"openbao", "openobserve", "grafana-loki", "opentelemetry-collector", "jaeger", "grafana-tempo",
}

var runIDPattern = regexp.MustCompile(`^[0-9a-f]{12}$`)

// Settings is everything the app reads from its environment and /bootstrap/env.
type Settings struct {
	Lang          string
	RunID         string
	OpenBaoURL    string
	OpenBaoToken  string
	OpenObserve   OpenObserveSettings
	LokiURL       string
	CollectorURL  string
	JaegerURL     string
	TempoURL      string
	BootstrapPath string
}

// OpenObserveSettings holds the OpenObserve endpoint and basic-auth credentials.
type OpenObserveSettings struct {
	URL      string
	Org      string
	Username string
	Password string
}

// Secrets returns the credential values that must never appear in output.
func (s Settings) Secrets() []string {
	return []string{s.OpenBaoToken, s.OpenObserve.Password}
}

// ScenarioConfig is the document stored in OpenBao at secret/cross-service/config.
type ScenarioConfig struct {
	ServiceNamePrefix string
	LogStream         string
	Greeting          string
}

// ServiceName is "<service_name_prefix>-<lang>".
func (c ScenarioConfig) ServiceName(lang string) string {
	return c.ServiceNamePrefix + "-" + lang
}

// Message is the log line "<greeting> <runId>".
func (c ScenarioConfig) Message(runID string) string {
	return c.Greeting + " " + runID
}

// Versions is the versions object of SCENARIO_RESULT (fixed key order).
type Versions struct {
	OpenBao                string `json:"openbao"`
	OpenObserve            string `json:"openobserve"`
	GrafanaLoki            string `json:"grafana-loki"`
	OpenTelemetryCollector string `json:"opentelemetry-collector"`
	Jaeger                 string `json:"jaeger"`
	GrafanaTempo           string `json:"grafana-tempo"`
}

// Checks is the checks object of SCENARIO_RESULT.
type Checks struct {
	OpenBaoConfig       bool `json:"openbaoConfig"`
	OpenObserveLog      bool `json:"openobserveLog"`
	LokiLog             bool `json:"lokiLog"`
	JaegerTrace         bool `json:"jaegerTrace"`
	TempoTrace          bool `json:"tempoTrace"`
	LogTraceCorrelation bool `json:"logTraceCorrelation"`
}

// All reports whether every check passed.
func (c Checks) All() bool {
	return c.OpenBaoConfig && c.OpenObserveLog && c.LokiLog && c.JaegerTrace && c.TempoTrace &&
		c.LogTraceCorrelation
}

// Result is the SCENARIO_RESULT document.
type Result struct {
	Lang        string   `json:"lang"`
	RunID       string   `json:"runId"`
	ServiceName string   `json:"serviceName"`
	TraceID     string   `json:"traceId"`
	Versions    Versions `json:"versions"`
	Checks      Checks   `json:"checks"`
	Errors      []string `json:"errors"`
	OK          bool     `json:"ok"`
}

// AddError records a failure; secrets are scrubbed before the text is stored.
func (r *Result) AddError(step string, err error, secrets []string) {
	if err == nil {
		return
	}
	r.Errors = append(r.Errors, Scrub(step+": "+err.Error(), secrets))
}

// Finish computes OK: every check passed and nothing failed.
func (r *Result) Finish() {
	if r.Errors == nil {
		r.Errors = []string{}
	}
	r.OK = r.Checks.All() && len(r.Errors) == 0
}

// Line renders the single stdout line, scrubbing secrets once more.
func (r Result) Line(secrets []string) (string, error) {
	r.Finish()
	b, err := json.Marshal(r)
	if err != nil {
		return "", err
	}
	return ResultPrefix + Scrub(string(b), secrets), nil
}

// Scrub replaces every non-trivial secret value in text with [REDACTED].
func Scrub(text string, secrets []string) string {
	sorted := append([]string(nil), secrets...)
	// Longest first, so a secret that contains another one is replaced whole.
	sort.Slice(sorted, func(i, j int) bool { return len(sorted[i]) > len(sorted[j]) })
	for _, s := range sorted {
		if len(s) >= 4 {
			text = strings.ReplaceAll(text, s, "[REDACTED]")
		}
	}
	return text
}

// ParseEnvFile reads KEY=value lines (blank lines and # comments are skipped, an optional
// "export " prefix and matching surrounding quotes are removed).
func ParseEnvFile(r io.Reader) (map[string]string, error) {
	out := map[string]string{}
	sc := bufio.NewScanner(r)
	n := 0
	for sc.Scan() {
		n++
		line := strings.TrimSpace(sc.Text())
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		line = strings.TrimPrefix(line, "export ")
		key, value, ok := strings.Cut(line, "=")
		key = strings.TrimSpace(key)
		if !ok || key == "" {
			return nil, fmt.Errorf("line %d is not KEY=value", n)
		}
		value = strings.TrimSpace(value)
		if len(value) >= 2 && (value[0] == '"' || value[0] == '\'') && value[len(value)-1] == value[0] {
			value = value[1 : len(value)-1]
		}
		out[key] = value
	}
	if err := sc.Err(); err != nil {
		return nil, err
	}
	return out, nil
}

// LoadSettings builds the settings from getenv (process environment) and the bootstrap
// env file. Values in the process environment win over the bootstrap file.
func LoadSettings(getenv func(string) string, readFile func(string) ([]byte, error)) (Settings, error) {
	s := Settings{
		Lang:          strings.TrimSpace(getenv("SCENARIO_LANG")),
		RunID:         strings.TrimSpace(getenv("SCENARIO_RUN_ID")),
		OpenBaoURL:    getenv("GROW_OPENBAO_URL"),
		LokiURL:       getenv("GROW_GRAFANA_LOKI_URL"),
		CollectorURL:  getenv("GROW_OPENTELEMETRY_COLLECTOR_URL"),
		JaegerURL:     getenv("GROW_JAEGER_URL"),
		TempoURL:      getenv("GROW_GRAFANA_TEMPO_URL"),
		BootstrapPath: getenv("GROW_BOOTSTRAP_ENV"),
		OpenObserve: OpenObserveSettings{
			URL: getenv("GROW_OPENOBSERVE_URL"),
			Org: getenv("GROW_OPENOBSERVE_ORG"),
		},
	}
	if s.Lang == "" {
		s.Lang = "go"
	}
	if s.BootstrapPath == "" {
		s.BootstrapPath = DefaultBootstrapEnv
	}
	if s.OpenObserve.Org == "" {
		s.OpenObserve.Org = "default"
	}
	if !runIDPattern.MatchString(s.RunID) {
		return s, fmt.Errorf("SCENARIO_RUN_ID must be 12 lower-case hex characters, got %q", s.RunID)
	}
	raw, err := readFile(s.BootstrapPath)
	if err != nil {
		return s, fmt.Errorf("read bootstrap env %s: %w", s.BootstrapPath, err)
	}
	boot, err := ParseEnvFile(strings.NewReader(string(raw)))
	if err != nil {
		return s, fmt.Errorf("parse bootstrap env %s: %w", s.BootstrapPath, err)
	}
	pick := func(name string) string {
		if v := getenv(name); v != "" {
			return v
		}
		return boot[name]
	}
	s.OpenBaoToken = pick("GROW_OPENBAO_TOKEN")
	s.OpenObserve.Username = pick("GROW_OPENOBSERVE_USERNAME")
	s.OpenObserve.Password = pick("GROW_OPENOBSERVE_PASSWORD")
	var missing []string
	for _, kv := range []struct{ name, value string }{
		{"GROW_OPENBAO_URL", s.OpenBaoURL},
		{"GROW_OPENBAO_TOKEN", s.OpenBaoToken},
		{"GROW_OPENOBSERVE_URL", s.OpenObserve.URL},
		{"GROW_OPENOBSERVE_USERNAME", s.OpenObserve.Username},
		{"GROW_OPENOBSERVE_PASSWORD", s.OpenObserve.Password},
		{"GROW_GRAFANA_LOKI_URL", s.LokiURL},
		{"GROW_OPENTELEMETRY_COLLECTOR_URL", s.CollectorURL},
		{"GROW_JAEGER_URL", s.JaegerURL},
		{"GROW_GRAFANA_TEMPO_URL", s.TempoURL},
	} {
		if strings.TrimSpace(kv.value) == "" {
			missing = append(missing, kv.name)
		}
	}
	if len(missing) > 0 {
		return s, fmt.Errorf("missing settings: %s", strings.Join(missing, ", "))
	}
	return s, nil
}

// ParseScenarioConfig validates the OpenBao document (all three fields are required strings).
func ParseScenarioConfig(data map[string]any) (ScenarioConfig, error) {
	get := func(key string) (string, error) {
		v, ok := data[key]
		if !ok {
			return "", fmt.Errorf("field %q is missing", key)
		}
		s, ok := v.(string)
		if !ok || strings.TrimSpace(s) == "" {
			return "", fmt.Errorf("field %q must be a non-empty string", key)
		}
		return s, nil
	}
	var c ScenarioConfig
	var errs []error
	var err error
	if c.ServiceNamePrefix, err = get("service_name_prefix"); err != nil {
		errs = append(errs, err)
	}
	if c.LogStream, err = get("log_stream"); err != nil {
		errs = append(errs, err)
	}
	if c.Greeting, err = get("greeting"); err != nil {
		errs = append(errs, err)
	}
	return c, errors.Join(errs...)
}

// TraceView is the part of a stored trace the checks need (both trace stores map to it).
type TraceView struct {
	TraceID   string
	SpanNames []string
}

// HasSpans reports whether the trace contains every given span name.
func (t TraceView) HasSpans(names ...string) bool {
	seen := map[string]bool{}
	for _, n := range t.SpanNames {
		seen[n] = true
	}
	for _, n := range names {
		if !seen[n] {
			return false
		}
	}
	return true
}

// Correlated is the logTraceCorrelation rule: both log records' trace ids equal the
// emitted trace id, which equals both stored traces' ids, and both traces hold both spans.
// Ids are compared case-insensitively; an empty emitted id never correlates.
func Correlated(emitted, openobserveLog, lokiLog string, jaeger, tempo *TraceView) bool {
	want := strings.ToLower(strings.TrimSpace(emitted))
	if want == "" || jaeger == nil || tempo == nil {
		return false
	}
	for _, id := range []string{openobserveLog, lokiLog, jaeger.TraceID, tempo.TraceID} {
		if strings.ToLower(strings.TrimSpace(id)) != want {
			return false
		}
	}
	return jaeger.HasSpans(RootSpanName, ChildSpanName) && tempo.HasSpans(RootSpanName, ChildSpanName)
}

// ModuleVersions maps the six package keys to the versions linked into this binary
// (from the Go build info; a replace directive's version wins). Unknown keys stay "".
func ModuleVersions(info *debug.BuildInfo) Versions {
	found := map[string]string{}
	if info != nil {
		for _, dep := range info.Deps {
			if dep == nil {
				continue
			}
			mod := dep
			if dep.Replace != nil && dep.Replace.Version != "" {
				mod = &debug.Module{Path: dep.Path, Version: dep.Replace.Version}
			}
			if !strings.HasPrefix(mod.Path, modulePrefix) || !strings.HasSuffix(mod.Path, moduleSuffix) {
				continue
			}
			key := strings.TrimSuffix(strings.TrimPrefix(mod.Path, modulePrefix), moduleSuffix)
			found[key] = strings.TrimPrefix(mod.Version, "v")
		}
	}
	return Versions{
		OpenBao:                found["openbao"],
		OpenObserve:            found["openobserve"],
		GrafanaLoki:            found["grafana-loki"],
		OpenTelemetryCollector: found["opentelemetry-collector"],
		Jaeger:                 found["jaeger"],
		GrafanaTempo:           found["grafana-tempo"],
	}
}

// LokiSelector is the LogQL stream selector of one run.
func LokiSelector(runID string) string {
	return `{scenario_run="` + runID + `"}`
}

// LokiAllowedLabels is the default label allowlist plus scenario_run, so the run label is
// an index label (queryable with a stream selector) instead of structured metadata.
func LokiAllowedLabels(defaults []string) []string {
	out := append([]string(nil), defaults...)
	for _, l := range out {
		if l == "scenario_run" {
			return out
		}
	}
	return append(out, "scenario_run")
}

// stderrf writes a diagnostic line (never secrets) to stderr; stdout carries only the result.
func stderrf(secrets []string, format string, args ...any) {
	_, _ = fmt.Fprintln(os.Stderr, Scrub(fmt.Sprintf(format, args...), secrets))
}
