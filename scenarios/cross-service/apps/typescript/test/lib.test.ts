// Unit tests of the scenario helpers: node --test test/lib.test.ts (no stack, no packages).

import assert from "node:assert/strict";
import { describe, it } from "node:test";

import {
  CHECK_NAMES,
  CHILD_SPAN,
  ROOT_SPAN,
  correlated,
  describeError,
  emptyResult,
  finalize,
  knownSecrets,
  lokiQuery,
  messageFor,
  newRunId,
  openobserveQuery,
  parseEnvFile,
  parseScenarioConfig,
  resolveSettings,
  resultLine,
  retryUntil,
  serviceNameFor,
  traceHasSpans,
} from "../src/lib.ts";

const VERSIONS = {
  openbao: "0.2.0",
  openobserve: "0.2.0",
  "grafana-loki": "0.2.0",
  "opentelemetry-collector": "0.2.0",
  jaeger: "0.2.0",
  "grafana-tempo": "0.2.0",
};
const TRACE = "0123456789abcdef0123456789abcdef";
const BOTH = [{ name: ROOT_SPAN }, { name: CHILD_SPAN }];

describe("parseEnvFile", () => {
  it("reads KEY=value lines, quotes, export and comments", () => {
    const env = parseEnvFile(
      "# comment\n\nGROW_OPENBAO_TOKEN=root\nexport A='x y'\nB=\"q\"\nC=a=b\n bad line\n1X=no\nC=last\r\n",
    );
    assert.deepEqual(env, { GROW_OPENBAO_TOKEN: "root", A: "x y", B: "q", C: "last" });
  });
});

describe("resolveSettings", () => {
  it("applies defaults and takes credentials from the bootstrap file", () => {
    const s = resolveSettings(
      { SCENARIO_RUN_ID: "0123456789ab", SCENARIO_LANG: "typescript" },
      { GROW_OPENBAO_TOKEN: "t0k", GROW_OPENOBSERVE_USERNAME: "u@x", GROW_OPENOBSERVE_PASSWORD: "pw" },
    );
    assert.equal(s.openbaoUrl, "http://openbao:8200");
    assert.equal(s.collectorUrl, "http://otel-collector:4318");
    assert.equal(s.openobserveOrg, "default");
    assert.equal(s.timeoutMs, 90_000);
    assert.equal(s.intervalMs, 2_000);
    assert.equal(s.openbaoToken, "t0k");
    assert.deepEqual(knownSecrets(s), ["t0k", "pw"]);
  });

  it("lets the process environment win and parses the timeouts", () => {
    const s = resolveSettings(
      { SCENARIO_RUN_ID: "abcdefabcdef", GROW_OPENBAO_TOKEN: "env", SCENARIO_TIMEOUT_S: "5", SCENARIO_INTERVAL_S: "0.5" },
      { GROW_OPENBAO_TOKEN: "file" },
    );
    assert.equal(s.openbaoToken, "env");
    assert.equal(s.timeoutMs, 5_000);
    assert.equal(s.intervalMs, 500);
    assert.equal(s.openobservePassword, undefined);
  });

  it("generates a run id and rejects a bad one", () => {
    assert.match(resolveSettings({}, {}).runId, /^[0-9a-f]{12}$/);
    assert.equal(newRunId(() => 0.99), "ffffffffffff");
    assert.throws(() => resolveSettings({ SCENARIO_RUN_ID: "XYZ" }, {}), /SCENARIO_RUN_ID/);
    assert.throws(() => resolveSettings({ SCENARIO_TIMEOUT_S: "-1" }, {}), /SCENARIO_TIMEOUT_S/);
  });
});

describe("scenario config", () => {
  it("parses the OpenBao fields", () => {
    const c = parseScenarioConfig({ service_name_prefix: "cross-service", log_stream: "cross_service", greeting: "hi" });
    assert.equal(serviceNameFor(c, "typescript"), "cross-service-typescript");
    assert.equal(messageFor(c, "0123456789ab"), "hi 0123456789ab");
  });

  it("names a missing field", () => {
    assert.throws(() => parseScenarioConfig({ service_name_prefix: "p", log_stream: "s" }), /"greeting"/);
  });
});

describe("queries", () => {
  it("builds the OpenObserve SQL and the LogQL selector", () => {
    assert.equal(
      openobserveQuery("cross_service", "0123456789ab"),
      `SELECT * FROM "cross_service" WHERE run = '0123456789ab' ORDER BY _timestamp DESC`,
    );
    assert.equal(lokiQuery("0123456789ab"), '{scenario_run="0123456789ab"}');
    assert.throws(() => openobserveQuery("bad\"name", "0123456789ab"));
    assert.throws(() => openobserveQuery("ok", "x' OR 1=1"));
    assert.throws(() => lokiQuery('"}'));
  });
});

describe("correlation", () => {
  const trace = { traceId: TRACE, spans: BOTH };
  const log = { body: "b", traceId: TRACE };

  it("passes when every id matches and both spans exist", () => {
    assert.equal(traceHasSpans(trace, [ROOT_SPAN, CHILD_SPAN]), true);
    assert.equal(correlated(TRACE, log, { body: "b", traceId: TRACE.toUpperCase() }, trace, trace), true);
  });

  it("fails on a missing record, other id or missing span", () => {
    assert.equal(correlated(null, log, log, trace, trace), false);
    assert.equal(correlated("short", log, log, trace, trace), false);
    assert.equal(correlated(TRACE, null, log, trace, trace), false);
    assert.equal(correlated(TRACE, { body: "b" }, log, trace, trace), false);
    assert.equal(correlated(TRACE, log, log, { traceId: "f".repeat(32), spans: BOTH }, trace), false);
    assert.equal(correlated(TRACE, log, log, trace, { traceId: TRACE, spans: [{ name: ROOT_SPAN }] }), false);
    assert.equal(traceHasSpans(null, [ROOT_SPAN]), false);
  });
});

describe("result", () => {
  it("is ok only when every check passed and there is no error", () => {
    const r = emptyResult("typescript", "0123456789ab", VERSIONS);
    assert.equal(finalize(r).ok, false);
    for (const n of CHECK_NAMES) r.checks[n] = true;
    assert.equal(finalize(r).ok, true);
    r.errors.push("x");
    assert.equal(finalize(r).ok, false);
    const line = resultLine(r);
    assert.ok(line.startsWith("SCENARIO_RESULT {"));
    assert.equal(line.includes("\n"), false);
    const parsed = JSON.parse(line.slice("SCENARIO_RESULT ".length));
    assert.deepEqual(Object.keys(parsed), ["lang", "runId", "serviceName", "traceId", "versions", "checks", "errors", "ok"]);
  });
});

describe("describeError", () => {
  it("redacts known secrets, follows causes and caps the length", () => {
    const err = Object.assign(new Error("token s3cr3t rejected", { cause: new Error("inner s3cr3t") }), { code: "AUTH" });
    const text = describeError("openbao", err, ["s3cr3t"]);
    assert.equal(text, "openbao: Error[AUTH]: token [REDACTED] rejected <- Error: inner [REDACTED]");
    assert.equal(describeError("x", "plain"), "x: plain");
    assert.ok(describeError("x", new Error("a".repeat(2000))).length <= 600);
  });
});

describe("retryUntil", () => {
  it("retries errors until success", async () => {
    let t = 0;
    let calls = 0;
    const value = await retryUntil(
      10_000,
      1_000,
      async () => {
        calls++;
        if (calls < 3) throw new Error("not yet");
        return "done";
      },
      () => t,
      async (ms) => {
        t += ms;
      },
    );
    assert.equal(value, "done");
    assert.equal(calls, 3);
    assert.equal(t, 2_000);
  });

  it("rethrows the last error after the deadline", async () => {
    let t = 0;
    await assert.rejects(
      retryUntil(
        3_000,
        2_000,
        async (remaining) => {
          throw new Error(`left ${remaining}`);
        },
        () => t,
        async (ms) => {
          t += ms;
        },
      ),
      /left 1$/,
    );
  });
});
