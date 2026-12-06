package codes.grow.scenario.crossservice;

import codes.grow.packages.jaeger.JaegerClient;
import codes.grow.packages.loki.LokiClient;
import codes.grow.packages.loki.LokiLogClientOptions;
import codes.grow.packages.openbao.KvSecret;
import codes.grow.packages.openbao.OpenBaoClient;
import codes.grow.packages.openobserve.LogClientOptions;
import codes.grow.packages.openobserve.OpenObserveClient;
import codes.grow.packages.otelcollector.OtelCollectorConfig;
import codes.grow.packages.otelcollector.OtelCollectorTracing;
import codes.grow.packages.otelcollector.tracing.Spans;
import codes.grow.packages.otelcollector.tracing.TracingConfig;
import codes.grow.packages.otelcollector.tracing.TracingHandle;
import codes.grow.packages.tempo.TempoClient;
import java.io.IOException;
import java.io.PrintStream;
import java.nio.charset.StandardCharsets;
import java.nio.file.Path;
import java.time.Duration;
import java.util.ArrayList;
import java.util.Base64;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/**
 * Cross-service scenario (GRO-1385), Java edition. Uses only the six published Grow Codes packages:
 *
 * <ol>
 *   <li>reads {@code secret/cross-service/config} from OpenBao (service name prefix, OpenObserve
 *       stream, greeting);
 *   <li>starts tracing with the opentelemetry-collector package (sampler {@code always_on});
 *   <li>opens an OpenObserve and a Grafana Loki log client;
 *   <li>in span {@code cross-service-scenario} › {@code emit-logs} logs {@code INFO "<greeting>
 *       <runId>"} with {@code run} and {@code lang} to both;
 *   <li>flushes and shuts everything down;
 *   <li>waits for the log in OpenObserve and Loki and for the trace (2 spans) in Jaeger and Tempo;
 *   <li>prints exactly one {@code SCENARIO_RESULT <json>} line on stdout and exits 0 iff ok.
 * </ol>
 *
 * Diagnostics go to stderr; credentials are never printed.
 */
public final class Main {

  /** Environment variables that override the bootstrap env file path, first match wins. */
  public static final List<String> BOOTSTRAP_PATH_ENVS =
      List.of("GROW_BOOTSTRAP_ENV", "SCENARIO_BOOTSTRAP_ENV");

  private static final Duration BOOTSTRAP_WAIT = Duration.ofSeconds(30);
  private static final Duration FLUSH_TIMEOUT = Duration.ofSeconds(30);
  private static final int MIN_SPANS = 2;

  private Main() {}

  /**
   * Entry point.
   *
   * @param args ignored
   */
  public static void main(String[] args) {
    PrintStream stdout = System.out;
    // Only the result line may reach stdout: anything a library prints goes to stderr.
    System.setOut(System.err);
    int code;
    try {
      code = run(System.getenv(), stdout);
    } catch (RuntimeException | Error e) {
      // last resort: still print a result line so run.sh can report the failure
      ScenarioResult r = new ScenarioResult(System.getenv().getOrDefault("SCENARIO_LANG", "java"), "");
      r.error("unexpected: " + e.getClass().getSimpleName());
      stdout.println(r.line());
      code = 1;
    }
    stdout.flush();
    System.exit(code); // HTTP client threads must not keep the JVM alive
  }

  /**
   * Runs the scenario.
   *
   * @param env process environment
   * @param stdout where the result line goes
   * @return exit code (0 iff ok)
   */
  static int run(Map<String, String> env, PrintStream stdout) {
    Settings s = Settings.fromEnv(env);
    ScenarioResult r = new ScenarioResult(s.lang(), s.runId());
    s.problems().forEach(r::error);
    recordVersions(r);

    BootstrapEnv boot;
    Path bootPath =
        BOOTSTRAP_PATH_ENVS.stream()
            .map(env::get)
            .filter(p -> p != null && !p.isBlank())
            .findFirst()
            .map(Path::of)
            .orElse(BootstrapEnv.DEFAULT_PATH);
    try {
      boot = BootstrapEnv.read(bootPath, BOOTSTRAP_WAIT);
    } catch (IOException e) {
      r.error("bootstrap: " + e.getMessage());
      boot = BootstrapEnv.empty();
    }
    String token = boot.getOrEnv("GROW_OPENBAO_TOKEN", env).orElse(null);
    String ooUser = boot.getOrEnv("GROW_OPENOBSERVE_USERNAME", env).orElse(null);
    String ooPassword = boot.getOrEnv("GROW_OPENOBSERVE_PASSWORD", env).orElse(null);
    List<String> secrets = new ArrayList<>();
    secrets.add(token);
    secrets.add(ooPassword);
    if (ooUser != null && ooPassword != null) {
      secrets.add(
          Base64.getEncoder()
              .encodeToString((ooUser + ":" + ooPassword).getBytes(StandardCharsets.UTF_8)));
    }
    Redactor red = new Redactor(secrets);

    // 1. config from OpenBao
    ScenarioConfig cfg = readConfig(s, token, r, red);
    String serviceName = s.serviceName(cfg.servicePrefix());
    r.serviceName(serviceName);
    info("service " + serviceName + ", run " + s.runId());

    // 2-5. emit spans and logs
    emit(s, cfg, serviceName, ooUser, ooPassword, r, red);

    // 6. read everything back
    verify(s, cfg, ooUser, ooPassword, r, red);

    stdout.println(r.line());
    stdout.flush();
    info(r.ok() ? "ok" : "FAILED: " + String.join("; ", r.errors()));
    return r.ok() ? 0 : 1;
  }

  /** Values read from OpenBao (defaults when the read fails, so the rest still runs). */
  record ScenarioConfig(String servicePrefix, String logStream, String greeting) {
    static final ScenarioConfig DEFAULTS =
        new ScenarioConfig("cross-service", "cross_service", "hello-from-openbao");
  }

  static ScenarioConfig readConfig(Settings s, String token, ScenarioResult r, Redactor red) {
    if (token == null) {
      r.error("openbao: GROW_OPENBAO_TOKEN missing in the bootstrap env");
      return ScenarioConfig.DEFAULTS;
    }
    try (OpenBaoClient bao = OpenBaoClient.builder().url(s.openbaoUrl()).token(token).build()) {
      KvSecret secret =
          Waits.until(
              Duration.ofSeconds(30),
              s.interval(),
              left -> bao.kvV2(Settings.KV_MOUNT).read(Settings.KV_PATH));
      Map<String, Object> data = secret.data();
      List<String> missing = new ArrayList<>();
      String prefix = field(data, "service_name_prefix", missing);
      String stream = field(data, "log_stream", missing);
      String greeting = field(data, "greeting", missing);
      if (!missing.isEmpty()) {
        r.error("openbao: " + Settings.KV_PATH + " lacks " + String.join(", ", missing));
        return ScenarioConfig.DEFAULTS;
      }
      r.check("openbaoConfig", true);
      return new ScenarioConfig(prefix, stream, greeting);
    } catch (RuntimeException e) {
      r.error("openbao: " + describe(e, red));
      return ScenarioConfig.DEFAULTS;
    }
  }

  private static String field(Map<String, Object> data, String key, List<String> missing) {
    Object v = data.get(key);
    if (v == null || v.toString().isBlank()) {
      missing.add(key);
      return "";
    }
    return v.toString();
  }

  static void emit(
      Settings s,
      ScenarioConfig cfg,
      String serviceName,
      String ooUser,
      String ooPassword,
      ScenarioResult r,
      Redactor red) {
    TracingHandle tracing;
    try {
      tracing =
          OtelCollectorTracing.initTracing(
              TracingConfig.builder(serviceName)
                  .endpoint(s.collectorUrl())
                  .protocol(TracingConfig.Protocol.HTTP_PROTOBUF)
                  .sampler(TracingConfig.SamplerType.ALWAYS_ON)
                  .resourceAttributes(Map.of("scenario.run", s.runId(), "scenario.lang", s.lang()))
                  .build(),
              OtelCollectorConfig.builder()
                  .url(s.collectorUrl())
                  .protocol("http/protobuf")
                  .build());
    } catch (RuntimeException e) {
      r.error("otel-collector: initTracing: " + describe(e, red));
      return;
    }

    OpenObserveClient oo = null;
    codes.grow.packages.openobserve.logging.BatchingLogClient ooLogs = null;
    LokiClient loki = null;
    codes.grow.packages.loki.logging.BatchingLogClient lokiLogs = null;
    try {
      try {
        OpenObserveClient.Builder b =
            OpenObserveClient.builder()
                .url(s.openobserveUrl())
                .org(s.openobserveOrg())
                .stream(cfg.logStream());
        if (ooUser != null) {
          b.user(ooUser);
        }
        if (ooPassword != null) {
          b.password(ooPassword);
        }
        oo = b.build();
        ooLogs =
            oo.logClient(
                LogClientOptions.builder()
                    .stream(cfg.logStream())
                    .resource(Map.of("service.name", serviceName))
                    .build());
      } catch (RuntimeException e) {
        r.error("openobserve: log client: " + describe(e, red));
      }
      try {
        loki = LokiClient.builder().url(s.lokiUrl()).build();
        lokiLogs =
            loki.logClient(
                LokiLogClientOptions.builder()
                    .resource(Map.of("service_name", serviceName, "scenario_run", s.runId()))
                    .allowedLabels(List.of("service_name", "scenario_run", "level"))
                    .build());
      } catch (RuntimeException e) {
        r.error("grafana-loki: log client: " + describe(e, red));
      }

      final codes.grow.packages.openobserve.logging.BatchingLogClient ooFinal = ooLogs;
      final codes.grow.packages.loki.logging.BatchingLogClient lokiFinal = lokiLogs;
      Map<String, Object> attrs = new LinkedHashMap<>();
      attrs.put("run", s.runId());
      attrs.put("lang", s.lang());
      String message = s.message(cfg.greeting());
      String traceId =
          Spans.withSpan(
              ScenarioResult.ROOT_SPAN,
              () -> {
                Spans.withSpan(
                    ScenarioResult.CHILD_SPAN,
                    () -> {
                      if (ooFinal != null) {
                        ooFinal.logger("cross-service").info(message, attrs);
                      }
                      if (lokiFinal != null) {
                        lokiFinal.logger("cross-service").info(message, attrs);
                      }
                    });
                return Spans.currentTraceId().orElse("");
              });
      r.traceId(ScenarioResult.normalize(traceId));
      if (traceId.isEmpty()) {
        r.error("otel-collector: no active trace id inside the root span");
      }
      info("trace " + r.traceId());
    } catch (RuntimeException e) {
      r.error("spans: " + describe(e, red));
    } finally {
      try {
        tracing.forceFlush(FLUSH_TIMEOUT);
      } catch (RuntimeException e) {
        r.error("otel-collector: forceFlush: " + describe(e, red));
      }
      try {
        tracing.shutdown();
      } catch (RuntimeException e) {
        r.error("otel-collector: shutdown: " + describe(e, red));
      }
      if (ooLogs != null) {
        closeOpenObserveLogs(ooLogs, r, red);
      }
      if (lokiLogs != null) {
        closeLokiLogs(lokiLogs, r, red);
      }
      closeQuietly(oo);
      closeQuietly(loki);
    }
  }

  private static void closeOpenObserveLogs(
      codes.grow.packages.openobserve.logging.BatchingLogClient logs,
      ScenarioResult r,
      Redactor red) {
    try {
      logs.flush(FLUSH_TIMEOUT);
      logs.close();
      var st = logs.stats();
      if (st.failed() > 0 || st.dropped() > 0) {
        r.error("openobserve: " + st.failed() + " failed, " + st.dropped() + " dropped records");
      }
    } catch (RuntimeException e) {
      r.error("openobserve: flush: " + describe(e, red));
    }
  }

  private static void closeLokiLogs(
      codes.grow.packages.loki.logging.BatchingLogClient logs, ScenarioResult r, Redactor red) {
    try {
      logs.flush(FLUSH_TIMEOUT);
      logs.close();
      var st = logs.stats();
      if (st.failed() > 0 || st.dropped() > 0) {
        r.error("grafana-loki: " + st.failed() + " failed, " + st.dropped() + " dropped records");
      }
    } catch (RuntimeException e) {
      r.error("grafana-loki: flush: " + describe(e, red));
    }
  }

  static void verify(
      Settings s,
      ScenarioConfig cfg,
      String ooUser,
      String ooPassword,
      ScenarioResult r,
      Redactor red) {
    String ooTrace = null;
    String lokiTrace = null;
    String jaegerTrace = null;
    String tempoTrace = null;
    List<String> jaegerSpans = List.of();
    List<String> tempoSpans = List.of();

    // OpenObserve
    OpenObserveClient.Builder ob =
        OpenObserveClient.builder()
            .url(s.openobserveUrl())
            .org(s.openobserveOrg())
            .stream(cfg.logStream());
    if (ooUser != null) {
      ob.user(ooUser);
    }
    if (ooPassword != null) {
      ob.password(ooPassword);
    }
    try (OpenObserveClient oo = ob.build()) {
      String sql = s.openobserveSql(cfg.logStream());
      var rec =
          Waits.until(
              s.timeout(),
              s.interval(),
              left ->
                  oo.logQuery(cfg.logStream())
                      .waitForLog(
                          sql,
                          codes.grow.packages.openobserve.logging.WaitForLogOptions.of(
                              left, s.interval())));
      ooTrace = rec.traceId().orElse(null);
      boolean bodyOk = rec.body() != null && rec.body().contains(s.runId());
      r.check("openobserveLog", bodyOk);
      if (!bodyOk) {
        r.error("openobserve: record body does not contain the run id");
      }
    } catch (RuntimeException e) {
      r.error("openobserve: waitForLog: " + describe(e, red));
    }

    // Grafana Loki
    try (LokiClient loki = LokiClient.builder().url(s.lokiUrl()).build()) {
      var rec =
          Waits.until(
              s.timeout(),
              s.interval(),
              left ->
                  loki.logQueryClient()
                      .waitForLog(
                          s.lokiQuery(),
                          codes.grow.packages.loki.logging.WaitForLogOptions.of(
                              left, s.interval())));
      lokiTrace = rec.traceId().orElse(null);
      boolean bodyOk = rec.body() != null && rec.body().contains(s.runId());
      r.check("lokiLog", bodyOk);
      if (!bodyOk) {
        r.error("grafana-loki: record body does not contain the run id");
      }
    } catch (RuntimeException e) {
      r.error("grafana-loki: waitForLog: " + describe(e, red));
    }

    String traceId = r.traceId();
    if (traceId.isEmpty()) {
      r.error("traces: no trace id was emitted; skipping Jaeger and Tempo");
    } else {
      // Jaeger
      try (JaegerClient jaeger = JaegerClient.builder().url(s.jaegerUrl()).build()) {
        var trace =
            Waits.until(
                s.timeout(),
                s.interval(),
                left ->
                    jaeger
                        .query()
                        .waitForTrace(
                            traceId,
                            new codes.grow.packages.jaeger.tracing.query.WaitForTraceOptions(
                                left, s.interval(), MIN_SPANS)));
        jaegerTrace = trace.traceId();
        jaegerSpans =
            trace.spans().stream()
                .map(codes.grow.packages.jaeger.tracing.query.Span::name)
                .toList();
        boolean ok = trace.spans().size() >= MIN_SPANS && ScenarioResult.hasBothSpans(jaegerSpans);
        r.check("jaegerTrace", ok);
        if (!ok) {
          r.error("jaeger: trace lacks the scenario spans: " + jaegerSpans);
        }
      } catch (RuntimeException e) {
        r.error("jaeger: waitForTrace: " + describe(e, red));
      }

      // Grafana Tempo
      try (TempoClient tempo = TempoClient.builder().url(s.tempoUrl()).build()) {
        var trace =
            Waits.until(
                s.timeout(),
                s.interval(),
                left ->
                    tempo
                        .query()
                        .waitForTrace(
                            traceId,
                            new codes.grow.packages.tempo.tracing.query.WaitForTraceOptions(
                                left, s.interval(), MIN_SPANS)));
        tempoTrace = trace.traceId();
        tempoSpans =
            trace.spans().stream()
                .map(codes.grow.packages.tempo.tracing.query.Span::name)
                .toList();
        boolean ok = trace.spans().size() >= MIN_SPANS && ScenarioResult.hasBothSpans(tempoSpans);
        r.check("tempoTrace", ok);
        if (!ok) {
          r.error("grafana-tempo: trace lacks the scenario spans: " + tempoSpans);
        }
      } catch (RuntimeException e) {
        r.error("grafana-tempo: waitForTrace: " + describe(e, red));
      }
    }

    boolean correlated =
        ScenarioResult.correlated(
            traceId, ooTrace, lokiTrace, jaegerTrace, jaegerSpans, tempoTrace, tempoSpans);
    r.check("logTraceCorrelation", correlated);
    if (!correlated) {
      r.error(
          "correlation: emitted="
              + traceId
              + " openobserve="
              + ooTrace
              + " loki="
              + lokiTrace
              + " jaeger="
              + jaegerTrace
              + " tempo="
              + tempoTrace);
    }
  }

  static void recordVersions(ScenarioResult r) {
    r.version("openbao", codes.grow.packages.openbao.core.SdkInfo.VERSION);
    r.version("openobserve", codes.grow.packages.openobserve.core.SdkInfo.VERSION);
    r.version("grafana-loki", codes.grow.packages.loki.core.SdkInfo.VERSION);
    r.version(
        "opentelemetry-collector", codes.grow.packages.otelcollector.core.SdkInfo.VERSION);
    r.version("jaeger", codes.grow.packages.jaeger.core.SdkInfo.VERSION);
    r.version("grafana-tempo", codes.grow.packages.tempo.core.SdkInfo.VERSION);
  }

  /**
   * A one-line, redacted description of an error and its causes.
   *
   * @param e error
   * @param red redactor
   * @return description
   */
  static String describe(Throwable e, Redactor red) {
    StringBuilder sb = new StringBuilder();
    Throwable t = e;
    int depth = 0;
    while (t != null && depth < 4) {
      if (depth > 0) {
        sb.append(" <- ");
      }
      sb.append(t.getClass().getSimpleName());
      if (t.getMessage() != null) {
        sb.append(": ").append(t.getMessage().replace('\n', ' '));
      }
      t = t.getCause() == t ? null : t.getCause();
      depth++;
    }
    return red.redact(sb.toString());
  }

  private static void closeQuietly(AutoCloseable c) {
    if (c == null) {
      return;
    }
    try {
      c.close();
    } catch (Exception e) {
      info("close: " + e.getClass().getSimpleName());
    }
  }

  private static void info(String message) {
    System.err.println("[cross-service-java] " + message);
  }
}
