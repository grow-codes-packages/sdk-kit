package codes.grow.scenario.crossservice;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertSame;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Duration;
import java.util.ArrayList;
import java.util.Iterator;
import java.util.List;
import java.util.Map;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicLong;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;

class ScenarioAppTest {

  private static final String TRACE = "4bf92f3577b34da6a3ce929d0e0e4736";
  private static final List<String> BOTH = List.of("cross-service-scenario", "emit-logs");

  // --- BootstrapEnv -------------------------------------------------------------------------

  @Test
  void bootstrapEnvParsesLinesQuotesCommentsAndExport() {
    BootstrapEnv env =
        BootstrapEnv.parse(
            List.of(
                "# written by bootstrap",
                "",
                "GROW_OPENBAO_TOKEN=root-token-value",
                "export GROW_OPENOBSERVE_USERNAME=\"root@example.com\"",
                "GROW_OPENOBSERVE_PASSWORD='p=ss word'",
                "NOEQUALS",
                "=novalue",
                "EMPTY="));
    assertEquals("root-token-value", env.get("GROW_OPENBAO_TOKEN").orElseThrow());
    assertEquals("root@example.com", env.get("GROW_OPENOBSERVE_USERNAME").orElseThrow());
    assertEquals("p=ss word", env.get("GROW_OPENOBSERVE_PASSWORD").orElseThrow());
    assertTrue(env.get("EMPTY").isEmpty());
    assertTrue(env.get("NOEQUALS").isEmpty());
    assertFalse(env.toString().contains("root-token-value"), "toString must not leak values");
  }

  @Test
  void bootstrapEnvFallsBackToProcessEnv() {
    BootstrapEnv env = BootstrapEnv.parse(List.of("A=file"));
    Map<String, String> proc = Map.of("A", "proc", "B", "proc-b", "C", "");
    assertEquals("file", env.getOrEnv("A", proc).orElseThrow());
    assertEquals("proc-b", env.getOrEnv("B", proc).orElseThrow());
    assertTrue(env.getOrEnv("C", proc).isEmpty());
    assertTrue(BootstrapEnv.empty().keys().isEmpty());
  }

  @Test
  void bootstrapEnvReadsFileAndTimesOutWhenMissing(@TempDir Path dir) throws IOException {
    Path f = dir.resolve("env");
    Files.writeString(f, "GROW_OPENBAO_TOKEN=t0k3n\n", StandardCharsets.UTF_8);
    assertEquals("t0k3n", BootstrapEnv.read(f, Duration.ZERO).get("GROW_OPENBAO_TOKEN").get());
    assertThrows(IOException.class, () -> BootstrapEnv.read(dir.resolve("missing"), Duration.ZERO));
  }

  // --- Settings -----------------------------------------------------------------------------

  @Test
  void settingsUseContractDefaults() {
    Settings s = Settings.fromEnv(Map.of());
    assertEquals("java", s.lang());
    assertTrue(s.runId().matches("[0-9a-f]{12}"));
    assertEquals("http://openbao:8200", s.openbaoUrl());
    assertEquals("http://openobserve:5080", s.openobserveUrl());
    assertEquals("default", s.openobserveOrg());
    assertEquals("http://loki:3100", s.lokiUrl());
    assertEquals("http://otel-collector:4318", s.collectorUrl());
    assertEquals("http://jaeger:16686", s.jaegerUrl());
    assertEquals("http://tempo:3200", s.tempoUrl());
    assertEquals(Duration.ofSeconds(90), s.timeout());
    assertEquals(Duration.ofSeconds(2), s.interval());
    assertTrue(s.problems().isEmpty());
  }

  @Test
  void settingsReadEnvAndBuildQueries() {
    Settings s =
        Settings.fromEnv(
            Map.of(
                "SCENARIO_LANG", "java",
                "SCENARIO_RUN_ID", "0123456789ab",
                "GROW_JAEGER_URL", " http://j:16686 ",
                "SCENARIO_TIMEOUT_SECONDS", "5"));
    assertEquals("0123456789ab", s.runId());
    assertEquals("http://j:16686", s.jaegerUrl());
    assertEquals(Duration.ofSeconds(5), s.timeout());
    assertEquals("cross-service-java", s.serviceName("cross-service"));
    assertEquals("hello-from-openbao 0123456789ab", s.message("hello-from-openbao"));
    assertEquals(
        "SELECT * FROM \"cross_service\" WHERE run = '0123456789ab'",
        s.openobserveSql("cross_service"));
    assertEquals("SELECT * FROM \"a\"\"b\" WHERE run = '0123456789ab'", s.openobserveSql("a\"b"));
    assertEquals("{scenario_run=\"0123456789ab\"}", s.lokiQuery());
  }

  @Test
  void settingsReplaceInvalidValuesAndReportThem() {
    Settings s =
        Settings.fromEnv(
            Map.of(
                "SCENARIO_LANG", "Java; rm",
                "SCENARIO_RUN_ID", "NOT-HEX",
                "SCENARIO_TIMEOUT_SECONDS", "abc"));
    assertEquals("java", s.lang());
    assertTrue(s.runId().matches("[0-9a-f]{12}"));
    assertEquals(Duration.ofSeconds(90), s.timeout());
    assertEquals(3, s.problems().size());
    assertEquals(
        1, Settings.fromEnv(Map.of("SCENARIO_TIMEOUT_SECONDS", "0")).problems().size());
  }

  // --- Redactor -----------------------------------------------------------------------------

  @Test
  void redactorMasksLongestSecretFirstAndIgnoresShortOnes() {
    List<String> secrets = new ArrayList<>();
    secrets.add("abcd");
    secrets.add("abcdefgh");
    secrets.add("xy");
    secrets.add(null);
    Redactor red = new Redactor(secrets);
    assertEquals("token [REDACTED] and [REDACTED] xy", red.redact("token abcdefgh and abcd xy"));
    assertEquals("", red.redact(null));
  }

  @Test
  void describeRedactsMessagesAndCauses() {
    Redactor red = new Redactor(List.of("s3cret-token"));
    RuntimeException e =
        new RuntimeException("outer s3cret-token", new IllegalStateException("inner\nline"));
    String d = Main.describe(e, red);
    assertEquals(
        "RuntimeException: outer [REDACTED] <- IllegalStateException: inner line", d);
  }

  // --- ScenarioResult -----------------------------------------------------------------------

  @Test
  void resultJsonHasTheContractShape() throws IOException {
    ScenarioResult r = new ScenarioResult("java", "0123456789ab");
    r.serviceName("cross-service-java");
    r.traceId(TRACE);
    for (String p : ScenarioResult.PACKAGES) {
      r.version(p, "0.2.0");
    }
    for (String c : ScenarioResult.CHECKS) {
      r.check(c, true);
    }
    assertTrue(r.ok());
    String line = r.line();
    assertTrue(line.startsWith("SCENARIO_RESULT {"));
    assertFalse(line.contains("\n"));
    JsonNode n = new ObjectMapper().readTree(line.substring(ScenarioResult.PREFIX.length()));
    assertEquals(
        List.of(
            "lang", "runId", "serviceName", "traceId", "versions", "checks", "errors", "ok"),
        names(n));
    assertEquals(ScenarioResult.PACKAGES, names(n.get("versions")));
    assertEquals(ScenarioResult.CHECKS, names(n.get("checks")));
    assertEquals("0.2.0", n.get("versions").get("grafana-tempo").asText());
    assertTrue(n.get("ok").asBoolean());
    assertEquals(0, n.get("errors").size());
  }

  @Test
  void resultIsNotOkWithAFailedCheckOrAnError() {
    ScenarioResult r = new ScenarioResult("java", "0123456789ab");
    for (String c : ScenarioResult.CHECKS) {
      r.check(c, true);
    }
    r.check("tempoTrace", false);
    assertFalse(r.ok());
    assertFalse(r.check("tempoTrace"));
    r.check("tempoTrace", true);
    r.error("boom");
    assertFalse(r.ok());
    assertEquals(List.of("boom"), r.errors());
    assertThrows(IllegalArgumentException.class, () -> r.check("nope", true));
    assertThrows(IllegalArgumentException.class, () -> r.version("nope", "1"));
  }

  @Test
  void correlationNeedsTheSameTraceEverywhereAndBothSpans() {
    String upper = TRACE.toUpperCase();
    assertTrue(ScenarioResult.correlated(TRACE, upper, TRACE, TRACE, BOTH, TRACE, BOTH));
    assertFalse(ScenarioResult.correlated("", "", "", "", BOTH, "", BOTH));
    assertFalse(ScenarioResult.correlated(TRACE, null, TRACE, TRACE, BOTH, TRACE, BOTH));
    assertFalse(
        ScenarioResult.correlated(
            TRACE, TRACE, "00000000000000000000000000000001", TRACE, BOTH, TRACE, BOTH));
    assertFalse(ScenarioResult.correlated(TRACE, TRACE, TRACE, null, BOTH, TRACE, BOTH));
    assertFalse(
        ScenarioResult.correlated(
            TRACE, TRACE, TRACE, TRACE, List.of("emit-logs"), TRACE, BOTH));
    assertFalse(ScenarioResult.correlated(TRACE, TRACE, TRACE, TRACE, BOTH, TRACE, null));
  }

  // --- Waits --------------------------------------------------------------------------------

  @Test
  void waitsRetriesUntilSuccess() {
    AtomicLong now = new AtomicLong();
    AtomicInteger calls = new AtomicInteger();
    String v =
        Waits.until(
            Duration.ofSeconds(10),
            Duration.ofSeconds(2),
            left -> {
              if (calls.incrementAndGet() < 3) {
                throw new IllegalStateException("not yet");
              }
              return "done after " + left.toSeconds();
            },
            now::get,
            d -> now.addAndGet(d.toNanos()));
    assertEquals("done after 6", v);
    assertEquals(3, calls.get());
  }

  @Test
  void waitsRethrowsTheLastErrorAfterTheDeadline() {
    AtomicLong now = new AtomicLong();
    IllegalStateException last = new IllegalStateException("still failing");
    IllegalStateException thrown =
        assertThrows(
            IllegalStateException.class,
            () ->
                Waits.until(
                    Duration.ofSeconds(5),
                    Duration.ofSeconds(2),
                    left -> {
                      now.addAndGet(Duration.ofSeconds(1).toNanos());
                      throw last;
                    },
                    now::get,
                    d -> now.addAndGet(d.toNanos())));
    assertSame(last, thrown);
  }

  // --- versions -----------------------------------------------------------------------------

  @Test
  void versionsComeFromThePublishedPackages() {
    ScenarioResult r = new ScenarioResult("java", "0123456789ab");
    Main.recordVersions(r);
    @SuppressWarnings("unchecked")
    Map<String, String> versions = (Map<String, String>) r.toMap().get("versions");
    String expected = System.getProperty("sdk.version.expected", "");
    for (String p : ScenarioResult.PACKAGES) {
      String v = versions.get(p);
      assertTrue(v.matches("\\d+\\.\\d+\\.\\d+.*"), p + " version " + v);
      if (!expected.isEmpty()) {
        assertEquals(expected, v, p);
      }
    }
  }

  private static List<String> names(JsonNode n) {
    List<String> out = new ArrayList<>();
    for (Iterator<String> it = n.fieldNames(); it.hasNext(); ) {
      out.add(it.next());
    }
    return out;
  }
}
