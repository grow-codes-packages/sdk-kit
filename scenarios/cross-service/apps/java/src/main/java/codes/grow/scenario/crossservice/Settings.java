package codes.grow.scenario.crossservice;

import java.security.SecureRandom;
import java.time.Duration;
import java.util.ArrayList;
import java.util.HexFormat;
import java.util.List;
import java.util.Map;
import java.util.regex.Pattern;

/**
 * Scenario settings from the environment compose sets (contract "App env"). Secrets are not here:
 * they come from {@link BootstrapEnv}.
 *
 * @param lang {@code SCENARIO_LANG} (default {@code java})
 * @param runId {@code SCENARIO_RUN_ID} (12 lower-hex; generated when unset)
 * @param openbaoUrl {@code GROW_OPENBAO_URL}
 * @param openobserveUrl {@code GROW_OPENOBSERVE_URL}
 * @param openobserveOrg {@code GROW_OPENOBSERVE_ORG}
 * @param lokiUrl {@code GROW_GRAFANA_LOKI_URL}
 * @param collectorUrl {@code GROW_OPENTELEMETRY_COLLECTOR_URL} (OTLP/HTTP base)
 * @param jaegerUrl {@code GROW_JAEGER_URL} (query API)
 * @param tempoUrl {@code GROW_GRAFANA_TEMPO_URL}
 * @param timeout wait budget of each query ({@code SCENARIO_TIMEOUT_SECONDS}, default 90 s)
 * @param interval poll interval of each query (2 s)
 * @param problems settings that were invalid and replaced by defaults
 */
public record Settings(
    String lang,
    String runId,
    String openbaoUrl,
    String openobserveUrl,
    String openobserveOrg,
    String lokiUrl,
    String collectorUrl,
    String jaegerUrl,
    String tempoUrl,
    Duration timeout,
    Duration interval,
    List<String> problems) {

  /** KV v2 mount of the scenario config. */
  public static final String KV_MOUNT = "secret";

  /** Path of the scenario config in {@link #KV_MOUNT}. */
  public static final String KV_PATH = "cross-service/config";

  private static final Pattern RUN_ID = Pattern.compile("[0-9a-f]{12}");
  private static final Pattern LANG = Pattern.compile("[a-z][a-z0-9-]{0,31}");

  /** Validates the record. */
  public Settings {
    problems = List.copyOf(problems);
  }

  /**
   * Reads the settings.
   *
   * @param env process environment
   * @return settings
   */
  public static Settings fromEnv(Map<String, String> env) {
    List<String> problems = new ArrayList<>();
    String lang = value(env, "SCENARIO_LANG", "java");
    if (!LANG.matcher(lang).matches()) {
      problems.add("SCENARIO_LANG is not a lower-case language name; using java");
      lang = "java";
    }
    String runId = value(env, "SCENARIO_RUN_ID", "");
    if (runId.isEmpty()) {
      runId = newRunId();
    } else if (!RUN_ID.matcher(runId).matches()) {
      problems.add("SCENARIO_RUN_ID must be 12 lower-case hex characters; generated a new one");
      runId = newRunId();
    }
    Duration timeout = Duration.ofSeconds(90);
    String t = value(env, "SCENARIO_TIMEOUT_SECONDS", "");
    if (!t.isEmpty()) {
      try {
        long s = Long.parseLong(t);
        if (s < 1 || s > 3600) {
          throw new NumberFormatException("out of range");
        }
        timeout = Duration.ofSeconds(s);
      } catch (NumberFormatException e) {
        problems.add("SCENARIO_TIMEOUT_SECONDS must be 1..3600; using 90");
      }
    }
    return new Settings(
        lang,
        runId,
        value(env, "GROW_OPENBAO_URL", "http://openbao:8200"),
        value(env, "GROW_OPENOBSERVE_URL", "http://openobserve:5080"),
        value(env, "GROW_OPENOBSERVE_ORG", "default"),
        value(env, "GROW_GRAFANA_LOKI_URL", "http://loki:3100"),
        value(env, "GROW_OPENTELEMETRY_COLLECTOR_URL", "http://otel-collector:4318"),
        value(env, "GROW_JAEGER_URL", "http://jaeger:16686"),
        value(env, "GROW_GRAFANA_TEMPO_URL", "http://tempo:3200"),
        timeout,
        Duration.ofSeconds(2),
        problems);
  }

  /**
   * A new random run id (12 lower-hex).
   *
   * @return run id
   */
  public static String newRunId() {
    byte[] b = new byte[6];
    new SecureRandom().nextBytes(b);
    return HexFormat.of().formatHex(b);
  }

  /**
   * The service name {@code <prefix>-<lang>}.
   *
   * @param prefix {@code service_name_prefix} from OpenBao
   * @return service name
   */
  public String serviceName(String prefix) {
    return prefix + "-" + lang;
  }

  /**
   * The log message {@code <greeting> <runId>}.
   *
   * @param greeting {@code greeting} from OpenBao
   * @return message
   */
  public String message(String greeting) {
    return greeting + " " + runId;
  }

  /**
   * The OpenObserve SQL that finds this run's record in a stream.
   *
   * @param stream stream name
   * @return SQL
   */
  public String openobserveSql(String stream) {
    return "SELECT * FROM \""
        + stream.replace("\"", "\"\"")
        + "\" WHERE run = '"
        + runId.replace("'", "''")
        + "'";
  }

  /**
   * The LogQL selector of this run's Loki stream.
   *
   * @return LogQL
   */
  public String lokiQuery() {
    return "{scenario_run=\"" + runId.replace("\\", "\\\\").replace("\"", "\\\"") + "\"}";
  }

  private static String value(Map<String, String> env, String key, String fallback) {
    String v = env.get(key);
    return v == null || v.isBlank() ? fallback : v.strip();
  }
}
