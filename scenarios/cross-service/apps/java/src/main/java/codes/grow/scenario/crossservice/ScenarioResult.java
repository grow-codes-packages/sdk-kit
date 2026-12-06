package codes.grow.scenario.crossservice;

import com.fasterxml.jackson.core.JsonProcessingException;
import com.fasterxml.jackson.databind.ObjectMapper;
import java.util.ArrayList;
import java.util.Collection;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;

/**
 * The scenario outcome, printed as the single stdout line {@code SCENARIO_RESULT <json>} (see
 * {@code scenarios/cross-service/README.md} and the GRO-1385 contract).
 */
public final class ScenarioResult {

  /** Prefix of the result line. */
  public static final String PREFIX = "SCENARIO_RESULT ";

  /** Package keys in the order of the {@code versions} object. */
  public static final List<String> PACKAGES =
      List.of(
          "openbao",
          "openobserve",
          "grafana-loki",
          "opentelemetry-collector",
          "jaeger",
          "grafana-tempo");

  /** Check names in the order of the {@code checks} object. */
  public static final List<String> CHECKS =
      List.of(
          "openbaoConfig",
          "openobserveLog",
          "lokiLog",
          "jaegerTrace",
          "tempoTrace",
          "logTraceCorrelation");

  /** Name of the root span. */
  public static final String ROOT_SPAN = "cross-service-scenario";

  /** Name of the child span the logs are written in. */
  public static final String CHILD_SPAN = "emit-logs";

  private static final ObjectMapper JSON = new ObjectMapper();

  private final String lang;
  private final String runId;
  private String serviceName = "";
  private String traceId = "";
  private final Map<String, String> versions = new LinkedHashMap<>();
  private final Map<String, Boolean> checks = new LinkedHashMap<>();
  private final List<String> errors = new ArrayList<>();

  /**
   * Creates a result with every check false.
   *
   * @param lang scenario language
   * @param runId run id
   */
  public ScenarioResult(String lang, String runId) {
    this.lang = lang;
    this.runId = runId;
    for (String p : PACKAGES) {
      versions.put(p, "");
    }
    for (String c : CHECKS) {
      checks.put(c, false);
    }
  }

  /**
   * Sets the service name.
   *
   * @param serviceName service name
   */
  public void serviceName(String serviceName) {
    this.serviceName = serviceName == null ? "" : serviceName;
  }

  /**
   * Sets the trace id of the emitted spans.
   *
   * @param traceId trace id (32 lower-hex)
   */
  public void traceId(String traceId) {
    this.traceId = traceId == null ? "" : traceId;
  }

  /**
   * The trace id of the emitted spans.
   *
   * @return trace id, "" when unknown
   */
  public String traceId() {
    return traceId;
  }

  /**
   * Records the version of one package.
   *
   * @param key package key (one of {@link #PACKAGES})
   * @param version version
   */
  public void version(String key, String version) {
    if (!versions.containsKey(key)) {
      throw new IllegalArgumentException("unknown package " + key);
    }
    versions.put(key, version == null ? "" : version);
  }

  /**
   * Sets one check.
   *
   * @param name check name (one of {@link #CHECKS})
   * @param ok outcome
   */
  public void check(String name, boolean ok) {
    if (!checks.containsKey(name)) {
      throw new IllegalArgumentException("unknown check " + name);
    }
    checks.put(name, ok);
  }

  /**
   * Reads one check.
   *
   * @param name check name
   * @return outcome
   */
  public boolean check(String name) {
    return Boolean.TRUE.equals(checks.get(name));
  }

  /**
   * Adds an error message (already redacted by the caller).
   *
   * @param message message
   */
  public void error(String message) {
    errors.add(message);
  }

  /**
   * The error messages.
   *
   * @return errors
   */
  public List<String> errors() {
    return List.copyOf(errors);
  }

  /**
   * True when every check passed and no error was recorded.
   *
   * @return ok flag
   */
  public boolean ok() {
    return errors.isEmpty() && checks.values().stream().allMatch(Boolean::booleanValue);
  }

  /**
   * The result as an ordered map (the JSON shape).
   *
   * @return map
   */
  public Map<String, Object> toMap() {
    Map<String, Object> m = new LinkedHashMap<>();
    m.put("lang", lang);
    m.put("runId", runId);
    m.put("serviceName", serviceName);
    m.put("traceId", traceId);
    m.put("versions", new LinkedHashMap<>(versions));
    m.put("checks", new LinkedHashMap<>(checks));
    m.put("errors", List.copyOf(errors));
    m.put("ok", ok());
    return m;
  }

  /**
   * The JSON document (one line).
   *
   * @return JSON
   */
  public String toJson() {
    try {
      return JSON.writeValueAsString(toMap());
    } catch (JsonProcessingException e) {
      throw new IllegalStateException("cannot encode the scenario result", e);
    }
  }

  /**
   * The stdout line {@code SCENARIO_RESULT <json>}.
   *
   * @return line without a newline
   */
  public String line() {
    return PREFIX + toJson();
  }

  /**
   * The {@code logTraceCorrelation} rule: both log records carry the emitted trace id, Jaeger and
   * Tempo return that same trace, and both traces contain the root and the child span. Trace ids
   * compare case-insensitively.
   *
   * @param emitted trace id of the emitted spans
   * @param openobserveLogTraceId trace id on the OpenObserve record (null when not found)
   * @param lokiLogTraceId trace id on the Loki record (null when not found)
   * @param jaegerTraceId trace id Jaeger returned (null when not found)
   * @param jaegerSpanNames span names of the Jaeger trace
   * @param tempoTraceId trace id Tempo returned (null when not found)
   * @param tempoSpanNames span names of the Tempo trace
   * @return true when everything matches
   */
  public static boolean correlated(
      String emitted,
      String openobserveLogTraceId,
      String lokiLogTraceId,
      String jaegerTraceId,
      Collection<String> jaegerSpanNames,
      String tempoTraceId,
      Collection<String> tempoSpanNames) {
    String want = normalize(emitted);
    if (want.isEmpty()) {
      return false;
    }
    for (String id :
        new String[] {openobserveLogTraceId, lokiLogTraceId, jaegerTraceId, tempoTraceId}) {
      if (!want.equals(normalize(id))) {
        return false;
      }
    }
    return hasBothSpans(jaegerSpanNames) && hasBothSpans(tempoSpanNames);
  }

  /**
   * Whether the span names contain the root and the child span.
   *
   * @param names span names (null = none)
   * @return true when both are present
   */
  public static boolean hasBothSpans(Collection<String> names) {
    return names != null && names.contains(ROOT_SPAN) && names.contains(CHILD_SPAN);
  }

  /**
   * Lower-cases a trace id and strips surrounding white space; null gives "".
   *
   * @param id trace id
   * @return normalized id
   */
  public static String normalize(String id) {
    return id == null ? "" : id.strip().toLowerCase(Locale.ROOT);
  }
}
