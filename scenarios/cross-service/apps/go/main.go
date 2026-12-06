// Command cross-service-scenario is the Go app of the GRO-1385 cross-service scenario.
//
// It uses only the six PUBLISHED Grow SDK modules (github.com/grow-codes-packages/<key>/go):
// it reads its configuration from OpenBao, traces through the OpenTelemetry Collector, logs to
// OpenObserve and Grafana Loki, then reads the log records back and finds the trace in Jaeger
// and Grafana Tempo. It prints exactly one stdout line "SCENARIO_RESULT {json}" and exits 0
// only when every check passed. Credentials are never printed.
package main

import (
	"context"
	"fmt"
	"os"
	"runtime/debug"
	"strings"
	"sync"
	"time"

	loki "github.com/grow-codes-packages/grafana-loki/go"
	tempo "github.com/grow-codes-packages/grafana-tempo/go"
	jaeger "github.com/grow-codes-packages/jaeger/go"
	openbao "github.com/grow-codes-packages/openbao/go"
	openobserve "github.com/grow-codes-packages/openobserve/go"
	otelcollector "github.com/grow-codes-packages/opentelemetry-collector/go"
)

// overallTimeout bounds the whole run: setup, emitting and the four parallel 90 s waits.
const overallTimeout = 4 * time.Minute

func main() {
	os.Exit(run())
}

func run() int {
	info, _ := debug.ReadBuildInfo()
	res := Result{Versions: ModuleVersions(info), Errors: []string{}}

	settings, err := LoadSettings(os.Getenv, os.ReadFile)
	secrets := settings.Secrets()
	res.Lang, res.RunID = settings.Lang, settings.RunID
	if err != nil {
		res.AddError("settings", err, secrets)
		return emit(res, secrets)
	}

	ctx, cancel := context.WithTimeout(context.Background(), overallTimeout)
	defer cancel()
	sc := &scenario{s: settings, res: &res, secrets: secrets}
	sc.run(ctx)
	return emit(res, secrets)
}

// emit prints the single SCENARIO_RESULT line and returns the exit code.
func emit(res Result, secrets []string) int {
	line, err := res.Line(secrets)
	if err != nil {
		stderrf(secrets, "cannot encode the result: %v", err)
		fmt.Println(ResultPrefix + `{"ok":false,"errors":["result encoding failed"]}`)
		return 1
	}
	fmt.Println(line)
	res.Finish()
	if res.OK {
		return 0
	}
	return 1
}

type scenario struct {
	s       Settings
	res     *Result
	secrets []string
	mu      sync.Mutex
}

func (sc *scenario) fail(step string, err error) {
	sc.mu.Lock()
	defer sc.mu.Unlock()
	sc.res.AddError(step, err, sc.secrets)
}

func (sc *scenario) run(ctx context.Context) {
	// 1. Configuration from OpenBao (KV v2, mount "secret").
	cfg, err := sc.readConfig(ctx)
	if err != nil {
		sc.fail("openbao", err)
		return
	}
	sc.res.Checks.OpenBaoConfig = true
	service := cfg.ServiceName(sc.s.Lang)
	sc.res.ServiceName = service
	stderrf(sc.secrets, "[%s] config read from OpenBao: service=%s stream=%s", sc.s.Lang, service, cfg.LogStream)

	// 2. Tracing through the collector (OTLP http/protobuf, always_on).
	tracing, err := otelcollector.InitTracing(ctx, otelcollector.TracingConfig{
		ServiceName: service,
		Endpoint:    sc.s.CollectorURL,
		Protocol:    otelcollector.ProtocolHTTPProtobuf,
		Sampler:     otelcollector.SamplerAlwaysOn,
		ResourceAttributes: map[string]any{
			"scenario.run":  sc.s.RunID,
			"scenario.lang": sc.s.Lang,
		},
	})
	if err != nil {
		sc.fail("opentelemetry-collector initTracing", err)
		return
	}
	tracingDown := false
	defer func() {
		if !tracingDown {
			_ = tracing.Shutdown(context.Background())
		}
	}()

	// 3. Log clients: OpenObserve (stream from OpenBao) and Loki (run label).
	oo, ooLogs, err := sc.openObserve(cfg, service)
	if err != nil {
		sc.fail("openobserve client", err)
		return
	}
	defer func() { _ = oo.Close() }()
	lk, lkLogs, err := sc.loki(service)
	if err != nil {
		sc.fail("grafana-loki client", err)
		return
	}
	defer func() { _ = lk.Close() }()

	// 4. Root span with child span; the child sends the log line to both clients.
	tracer := tracing.Tracer("cross-service-scenario")
	rootCtx, root := otelcollector.StartSpan(ctx, RootSpanName, otelcollector.WithTracer(tracer),
		otelcollector.WithSpanAttributes(map[string]any{"scenario.run": sc.s.RunID, "scenario.lang": sc.s.Lang}))
	traceID, _ := otelcollector.CurrentTraceID(rootCtx)
	sc.res.TraceID = traceID
	childCtx, child := otelcollector.StartSpan(rootCtx, ChildSpanName, otelcollector.WithTracer(tracer))
	spanID, _ := otelcollector.CurrentSpanID(childCtx)
	msg := cfg.Message(sc.s.RunID)
	attrs := map[string]any{"run": sc.s.RunID, "lang": sc.s.Lang}
	ooLogs.Send(childCtx, openobserve.LogInput{
		Message: msg, Severity: openobserve.SeverityInfo, Attributes: attrs, TraceID: traceID, SpanID: spanID,
	})
	lkLogs.Send(childCtx, loki.LogInput{
		Message: msg, Severity: loki.SeverityInfo, Attributes: attrs, TraceID: traceID, SpanID: spanID,
	})
	child.End()
	root.End()
	stderrf(sc.secrets, "[%s] emitted trace %s and log %q", sc.s.Lang, traceID, msg)

	// 5. Flush and shut down tracing, flush and close both log clients.
	flushCtx, flushCancel := context.WithTimeout(ctx, 30*time.Second)
	if err := tracing.ForceFlush(flushCtx); err != nil {
		sc.fail("opentelemetry-collector forceFlush", err)
	}
	if err := tracing.Shutdown(flushCtx); err != nil {
		sc.fail("opentelemetry-collector shutdown", err)
	}
	tracingDown = true
	if err := ooLogs.Flush(flushCtx); err != nil {
		sc.fail("openobserve flush", err)
	}
	if err := ooLogs.Close(flushCtx); err != nil {
		sc.fail("openobserve close", err)
	}
	if err := lkLogs.Flush(flushCtx); err != nil {
		sc.fail("grafana-loki flush", err)
	}
	if err := lkLogs.Close(flushCtx); err != nil {
		sc.fail("grafana-loki close", err)
	}
	flushCancel()

	// 6. Read everything back, the four waits in parallel.
	sc.verify(ctx, oo, lk, cfg, traceID)
}

func (sc *scenario) readConfig(ctx context.Context) (ScenarioConfig, error) {
	bcfg, err := openbao.ConfigFromEnvWith(openbao.Config{
		CommonConfig: openbao.CommonConfig{URL: sc.s.OpenBaoURL},
		Token:        openbao.NewSecret(sc.s.OpenBaoToken),
		KVMount:      ConfigMount,
		KVVersion:    2,
	}, nil)
	if err != nil {
		return ScenarioConfig{}, err
	}
	client, err := openbao.NewClient(bcfg)
	if err != nil {
		return ScenarioConfig{}, err
	}
	defer func() { _ = client.Close() }()
	secret, err := client.KVv2(ConfigMount).Read(ctx, ConfigPath, nil)
	if err != nil {
		return ScenarioConfig{}, err
	}
	return ParseScenarioConfig(secret.Data)
}

func (sc *scenario) openObserve(cfg ScenarioConfig, service string) (*openobserve.Client, openobserve.LogClient, error) {
	ocfg, err := openobserve.ConfigFromEnvWith(openobserve.Config{
		CommonConfig: openobserve.CommonConfig{URL: sc.s.OpenObserve.URL},
		Org:          sc.s.OpenObserve.Org,
		User:         sc.s.OpenObserve.Username,
		Password:     openobserve.NewSecret(sc.s.OpenObserve.Password),
		Stream:       cfg.LogStream,
	}, nil)
	if err != nil {
		return nil, nil, err
	}
	client, err := openobserve.NewClient(ocfg)
	if err != nil {
		return nil, nil, err
	}
	logs, err := client.NewLogClient(cfg.LogStream, openobserve.LogClientOptions{
		Resource: map[string]openobserve.AttrValue{"service.name": service},
	})
	if err != nil {
		_ = client.Close()
		return nil, nil, err
	}
	return client, logs, nil
}

func (sc *scenario) loki(service string) (*loki.Client, loki.LogClient, error) {
	lcfg, err := loki.ConfigFromEnvWith(loki.Config{
		CommonConfig:  loki.CommonConfig{URL: sc.s.LokiURL},
		AllowedLabels: LokiAllowedLabels(loki.DefaultAllowedLabels),
	}, nil)
	if err != nil {
		return nil, nil, err
	}
	client, err := loki.NewClient(lcfg)
	if err != nil {
		return nil, nil, err
	}
	logs, err := client.NewLogClient(loki.LogClientOptions{
		Resource: map[string]loki.AttrValue{"service.name": service, "scenario_run": sc.s.RunID},
	})
	if err != nil {
		_ = client.Close()
		return nil, nil, err
	}
	return client, logs, nil
}

func (sc *scenario) verify(ctx context.Context, oo *openobserve.Client, lk *loki.Client, cfg ScenarioConfig, traceID string) {
	runID := sc.s.RunID
	var (
		wg                 sync.WaitGroup
		ooTrace, lokiTrace string
		jaegerView         *TraceView
		tempoView          *TraceView
	)
	wg.Add(4)
	go func() {
		defer wg.Done()
		rec, err := oo.LogQuery(cfg.LogStream).WaitForLog(ctx, runID, openobserve.WaitForLogOptions{
			Timeout: WaitTimeout, Interval: WaitInterval,
			Predicate: func(r openobserve.LogRecord) bool { return strings.Contains(r.Body, runID) },
		})
		if err != nil {
			sc.fail("openobserve waitForLog", err)
			return
		}
		sc.mu.Lock()
		ooTrace = rec.TraceID
		sc.res.Checks.OpenObserveLog = true
		sc.mu.Unlock()
	}()
	go func() {
		defer wg.Done()
		rec, err := lk.LogQuery().WaitForLog(ctx, LokiSelector(runID), loki.WaitForLogOptions{
			Timeout: WaitTimeout, Interval: WaitInterval,
			Predicate: func(r loki.LogRecord) bool { return strings.Contains(r.Body, runID) },
		})
		if err != nil {
			sc.fail("grafana-loki waitForLog", err)
			return
		}
		sc.mu.Lock()
		lokiTrace = rec.TraceID
		sc.res.Checks.LokiLog = true
		sc.mu.Unlock()
	}()
	go func() {
		defer wg.Done()
		view, err := waitJaeger(ctx, traceID)
		if err != nil {
			sc.fail("jaeger waitForTrace", err)
			return
		}
		sc.mu.Lock()
		jaegerView = view
		sc.res.Checks.JaegerTrace = true
		sc.mu.Unlock()
	}()
	go func() {
		defer wg.Done()
		view, err := waitTempo(ctx, traceID)
		if err != nil {
			sc.fail("grafana-tempo waitForTrace", err)
			return
		}
		sc.mu.Lock()
		tempoView = view
		sc.res.Checks.TempoTrace = true
		sc.mu.Unlock()
	}()
	wg.Wait()

	sc.res.Checks.LogTraceCorrelation = Correlated(traceID, ooTrace, lokiTrace, jaegerView, tempoView)
	if !sc.res.Checks.LogTraceCorrelation {
		detail := fmt.Sprintf("emitted=%s openobserve=%s loki=%s", traceID, ooTrace, lokiTrace)
		if jaegerView != nil {
			detail += fmt.Sprintf(" jaeger=%s spans=%v", jaegerView.TraceID, jaegerView.SpanNames)
		}
		if tempoView != nil {
			detail += fmt.Sprintf(" tempo=%s spans=%v", tempoView.TraceID, tempoView.SpanNames)
		}
		sc.fail("logTraceCorrelation", fmt.Errorf("trace ids or span names do not match (%s)", detail))
	}
}

func waitJaeger(ctx context.Context, traceID string) (*TraceView, error) {
	if traceID == "" {
		return nil, fmt.Errorf("no trace id was emitted")
	}
	client, err := jaeger.NewClientFromEnv()
	if err != nil {
		return nil, err
	}
	defer func() { _ = client.Close() }()
	tr, err := client.Query().WaitForTrace(ctx, traceID, jaeger.WaitForTraceOptions{
		Timeout: WaitTimeout, Interval: WaitInterval, MinSpans: 2,
	})
	if err != nil {
		return nil, err
	}
	view := &TraceView{TraceID: tr.TraceID}
	for _, sp := range tr.Spans {
		view.SpanNames = append(view.SpanNames, sp.Name)
	}
	return view, nil
}

func waitTempo(ctx context.Context, traceID string) (*TraceView, error) {
	if traceID == "" {
		return nil, fmt.Errorf("no trace id was emitted")
	}
	client, err := tempo.NewClientFromEnv()
	if err != nil {
		return nil, err
	}
	defer func() { _ = client.Close() }()
	tr, err := client.Query().WaitForTrace(ctx, traceID, tempo.WaitForTraceOptions{
		Timeout: WaitTimeout, Interval: WaitInterval, MinSpans: 2,
	})
	if err != nil {
		return nil, err
	}
	view := &TraceView{TraceID: tr.TraceID}
	for _, sp := range tr.Spans {
		view.SpanNames = append(view.SpanNames, sp.Name)
	}
	return view, nil
}
