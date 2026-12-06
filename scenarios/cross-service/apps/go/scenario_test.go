package main

import (
	"encoding/json"
	"errors"
	"runtime/debug"
	"strings"
	"testing"
)

func envFunc(m map[string]string) func(string) string {
	return func(k string) string { return m[k] }
}

func baseEnv() map[string]string {
	return map[string]string{
		"SCENARIO_LANG":                    "go",
		"SCENARIO_RUN_ID":                  "0123456789ab",
		"GROW_OPENBAO_URL":                 "http://openbao:8200",
		"GROW_OPENOBSERVE_URL":             "http://openobserve:5080",
		"GROW_GRAFANA_LOKI_URL":            "http://loki:3100",
		"GROW_OPENTELEMETRY_COLLECTOR_URL": "http://otel-collector:4318",
		"GROW_JAEGER_URL":                  "http://jaeger:16686",
		"GROW_GRAFANA_TEMPO_URL":           "http://tempo:3200",
	}
}

const bootFile = "# written by bootstrap\nexport GROW_OPENBAO_TOKEN=\"root-token-1234\"\n\nGROW_OPENOBSERVE_USERNAME=admin@x.local\nGROW_OPENOBSERVE_PASSWORD='Gw1-pass-word'\n"

func readBoot(path string) ([]byte, error) {
	if path != DefaultBootstrapEnv {
		return nil, errors.New("unexpected path " + path)
	}
	return []byte(bootFile), nil
}

func TestParseEnvFile(t *testing.T) {
	got, err := ParseEnvFile(strings.NewReader(bootFile))
	if err != nil {
		t.Fatal(err)
	}
	want := map[string]string{
		"GROW_OPENBAO_TOKEN":        "root-token-1234",
		"GROW_OPENOBSERVE_USERNAME": "admin@x.local",
		"GROW_OPENOBSERVE_PASSWORD": "Gw1-pass-word",
	}
	if len(got) != len(want) {
		t.Fatalf("got %d keys, want %d", len(got), len(want))
	}
	for k, v := range want {
		if got[k] != v {
			t.Errorf("%s = %q, want %q", k, got[k], v)
		}
	}
	if _, err := ParseEnvFile(strings.NewReader("no equals sign\n")); err == nil {
		t.Error("want an error for a line without '='")
	}
	if _, err := ParseEnvFile(strings.NewReader("=value\n")); err == nil {
		t.Error("want an error for an empty key")
	}
}

func TestLoadSettings(t *testing.T) {
	s, err := LoadSettings(envFunc(baseEnv()), readBoot)
	if err != nil {
		t.Fatal(err)
	}
	if s.OpenBaoToken != "root-token-1234" || s.OpenObserve.Username != "admin@x.local" ||
		s.OpenObserve.Password != "Gw1-pass-word" || s.OpenObserve.Org != "default" || s.Lang != "go" {
		t.Fatalf("unexpected settings: lang=%s org=%s user=%s", s.Lang, s.OpenObserve.Org, s.OpenObserve.Username)
	}

	env := baseEnv()
	env["GROW_OPENBAO_TOKEN"] = "from-process-env"
	env["GROW_BOOTSTRAP_ENV"] = "/elsewhere"
	env["SCENARIO_LANG"] = ""
	s, err = LoadSettings(envFunc(env), func(p string) ([]byte, error) {
		if p != "/elsewhere" {
			t.Fatalf("read %s", p)
		}
		return []byte(bootFile), nil
	})
	if err != nil {
		t.Fatal(err)
	}
	if s.OpenBaoToken != "from-process-env" || s.Lang != "go" {
		t.Fatalf("process env must win and lang default to go, got lang=%s", s.Lang)
	}
}

func TestLoadSettingsErrors(t *testing.T) {
	env := baseEnv()
	env["SCENARIO_RUN_ID"] = "XYZ"
	if _, err := LoadSettings(envFunc(env), readBoot); err == nil || !strings.Contains(err.Error(), "SCENARIO_RUN_ID") {
		t.Fatalf("want run id error, got %v", err)
	}
	if _, err := LoadSettings(envFunc(baseEnv()), func(string) ([]byte, error) { return nil, errors.New("nope") }); err == nil {
		t.Fatal("want read error")
	}
	if _, err := LoadSettings(envFunc(baseEnv()), func(string) ([]byte, error) { return []byte("bad line"), nil }); err == nil {
		t.Fatal("want parse error")
	}
	env = baseEnv()
	delete(env, "GROW_JAEGER_URL")
	_, err := LoadSettings(envFunc(env), func(string) ([]byte, error) { return []byte("GROW_OPENBAO_TOKEN=abcd\n"), nil })
	if err == nil || !strings.Contains(err.Error(), "GROW_JAEGER_URL") || !strings.Contains(err.Error(), "GROW_OPENOBSERVE_PASSWORD") {
		t.Fatalf("want missing settings, got %v", err)
	}
}

func TestParseScenarioConfig(t *testing.T) {
	c, err := ParseScenarioConfig(map[string]any{
		"service_name_prefix": "cross-service", "log_stream": "cross_service", "greeting": "hello-from-openbao",
	})
	if err != nil {
		t.Fatal(err)
	}
	if c.ServiceName("go") != "cross-service-go" || c.Message("0123456789ab") != "hello-from-openbao 0123456789ab" {
		t.Fatalf("unexpected derived values: %s / %s", c.ServiceName("go"), c.Message("0123456789ab"))
	}
	_, err = ParseScenarioConfig(map[string]any{"service_name_prefix": 3, "greeting": " "})
	if err == nil {
		t.Fatal("want an error")
	}
	for _, f := range []string{"service_name_prefix", "log_stream", "greeting"} {
		if !strings.Contains(err.Error(), f) {
			t.Errorf("error %q does not name %s", err, f)
		}
	}
}

func TestCorrelated(t *testing.T) {
	id := "4bf92f3577b34da6a3ce929d0e0e4736"
	full := &TraceView{TraceID: id, SpanNames: []string{ChildSpanName, RootSpanName}}
	if !Correlated(id, id, strings.ToUpper(id), full, full) {
		t.Fatal("matching ids must correlate (case-insensitive)")
	}
	other := "00000000000000000000000000000001"
	cases := map[string]bool{
		"empty emitted":   Correlated("", "", "", full, full),
		"openobserve off": Correlated(id, other, id, full, full),
		"loki off":        Correlated(id, id, "", full, full),
		"jaeger nil":      Correlated(id, id, id, nil, full),
		"tempo off":       Correlated(id, id, id, full, &TraceView{TraceID: other, SpanNames: full.SpanNames}),
		"missing span":    Correlated(id, id, id, full, &TraceView{TraceID: id, SpanNames: []string{RootSpanName}}),
	}
	for name, got := range cases {
		if got {
			t.Errorf("%s: want false", name)
		}
	}
}

func TestResultLineScrubsAndComputesOK(t *testing.T) {
	r := Result{Lang: "go", RunID: "0123456789ab", Errors: nil}
	r.Checks = Checks{true, true, true, true, true, true}
	line, err := r.Line(nil)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.HasPrefix(line, ResultPrefix) || strings.Contains(line, "\n") {
		t.Fatalf("bad line %q", line)
	}
	var doc map[string]any
	if err := json.Unmarshal([]byte(strings.TrimPrefix(line, ResultPrefix)), &doc); err != nil {
		t.Fatal(err)
	}
	if doc["ok"] != true {
		t.Fatalf("want ok=true, got %v", doc["ok"])
	}
	if errs, ok := doc["errors"].([]any); !ok || len(errs) != 0 {
		t.Fatalf("errors must be an empty list, got %v", doc["errors"])
	}
	for _, k := range []string{"lang", "runId", "serviceName", "traceId", "versions", "checks", "errors", "ok"} {
		if _, ok := doc[k]; !ok {
			t.Errorf("missing key %s", k)
		}
	}
	versions := doc["versions"].(map[string]any)
	for _, k := range PackageKeys {
		if _, ok := versions[k]; !ok {
			t.Errorf("versions missing %s", k)
		}
	}

	r.AddError("openbao", errors.New("permission denied for token s3cr3t-token"), []string{"s3cr3t-token", ""})
	r.AddError("noop", nil, nil)
	line, _ = r.Line([]string{"s3cr3t-token"})
	if strings.Contains(line, "s3cr3t-token") || !strings.Contains(line, "[REDACTED]") {
		t.Fatalf("secret not scrubbed: %s", line)
	}
	if !strings.Contains(line, `"ok":false`) {
		t.Fatalf("an error must make ok false: %s", line)
	}
}

func TestScrubLongestFirstAndShortValues(t *testing.T) {
	got := Scrub("abcdefgh abcd abc", []string{"abcd", "abcdefgh", "abc"})
	if got != "[REDACTED] [REDACTED] abc" {
		t.Fatalf("got %q", got)
	}
}

func TestModuleVersions(t *testing.T) {
	info := &debug.BuildInfo{Deps: []*debug.Module{
		{Path: "github.com/grow-codes-packages/openbao/go", Version: "v0.2.0"},
		{Path: "github.com/grow-codes-packages/openobserve/go", Version: "v0.2.1"},
		{Path: "github.com/grow-codes-packages/grafana-loki/go", Version: "v0.2.0",
			Replace: &debug.Module{Path: "../loki", Version: "v9.9.9"}},
		{Path: "github.com/grow-codes-packages/opentelemetry-collector/go", Version: "v1.0.0"},
		{Path: "github.com/grow-codes-packages/jaeger/go", Version: "v0.2.0"},
		{Path: "github.com/grow-codes-packages/grafana-tempo/go", Version: "v0.2.0"},
		{Path: "go.opentelemetry.io/otel", Version: "v1.47.0"},
		nil,
	}}
	v := ModuleVersions(info)
	want := Versions{"0.2.0", "0.2.1", "9.9.9", "1.0.0", "0.2.0", "0.2.0"}
	if v != want {
		t.Fatalf("got %+v want %+v", v, want)
	}
	if ModuleVersions(nil) != (Versions{}) {
		t.Fatal("nil build info must give empty versions")
	}
}

func TestLokiHelpers(t *testing.T) {
	if LokiSelector("0123456789ab") != `{scenario_run="0123456789ab"}` {
		t.Fatal(LokiSelector("0123456789ab"))
	}
	defaults := []string{"service_name", "level"}
	got := LokiAllowedLabels(defaults)
	if len(got) != 3 || got[2] != "scenario_run" || len(defaults) != 2 {
		t.Fatalf("got %v (defaults %v)", got, defaults)
	}
	if again := LokiAllowedLabels(got); len(again) != 3 {
		t.Fatalf("scenario_run added twice: %v", again)
	}
}

func TestChecksAll(t *testing.T) {
	c := Checks{true, true, true, true, true, false}
	if c.All() {
		t.Fatal("one false check must fail All")
	}
}
