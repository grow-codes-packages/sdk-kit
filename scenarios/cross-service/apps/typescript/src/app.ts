// Cross-service scenario, TypeScript: reads its config from OpenBao, traces through the
// OpenTelemetry Collector into Jaeger and Tempo, logs to OpenObserve and Loki, then reads every
// signal back with the published @grow-codes packages and prints one SCENARIO_RESULT line.
// stdout carries only that line; nothing here prints a credential.

import { readFileSync } from "node:fs";
import { createRequire } from "node:module";

import { TempoClient } from "@grow-codes/grafana-tempo";
import { DEFAULT_ALLOWED_LABELS, LokiClient } from "@grow-codes/grafana-loki";
import { JaegerClient } from "@grow-codes/jaeger";
import { OpenBaoClient } from "@grow-codes/openbao";
import { OpenObserveClient } from "@grow-codes/openobserve";
import {
  currentSpanId,
  currentTraceId,
  initTracing,
  withSpan,
} from "@grow-codes/opentelemetry-collector";

import {
  CHILD_SPAN,
  FALLBACK_CONFIG,
  OPENBAO_MOUNT,
  OPENBAO_PATH,
  PACKAGE_KEYS,
  type PackageKey,
  ROOT_SPAN,
  type ScenarioConfig,
  type ScenarioResult,
  type Settings,
  correlated,
  describeError,
  emptyResult,
  finalize,
  knownSecrets,
  lokiQuery,
  messageFor,
  openobserveQuery,
  parseEnvFile,
  parseScenarioConfig,
  resolveSettings,
  resultLine,
  retryUntil,
  serviceNameFor,
  traceHasSpans,
} from "./lib.ts";

/** Path of the bootstrap env file (`KEY=value` lines written by the bootstrap service). */
const BOOTSTRAP_ENV = process.env.GROW_BOOTSTRAP_ENV || process.env.SCENARIO_BOOTSTRAP_ENV || "/bootstrap/env";
/** Per-call budget of the SDK clients (the waits below have their own budget). */
const CALL_TIMEOUTS = { connectTimeoutMs: 5_000, requestTimeoutMs: 15_000, totalTimeoutMs: 30_000 };
/** Flush budget of the tracer provider and the log clients. */
const FLUSH_TIMEOUT_MS = 30_000;
/** Label added to Loki's cardinality-guard allowlist so the run can be selected by label. */
const RUN_LABEL = "scenario_run";

interface LogClientLike {
  send(record: {
    message: string;
    attributes?: Record<string, string>;
    traceId?: string;
    spanId?: string;
  }): void;
  flush(timeoutMs?: number): Promise<void>;
  stats(): { failed: number; dropped: number };
}

const require = createRequire(import.meta.url);

/** Credential values known so far, replaced by `[REDACTED]` in every error text. */
let activeSecrets: string[] = [];

/** Installed version of every scenario package (from its package.json). */
function packageVersions(): Record<PackageKey, string> {
  const out = {} as Record<PackageKey, string>;
  for (const key of PACKAGE_KEYS) {
    try {
      out[key] = (require(`@grow-codes/${key}/package.json`) as { version: string }).version;
    } catch {
      out[key] = "unknown";
    }
  }
  return out;
}

function readBootstrap(result: ScenarioResult): Record<string, string> {
  try {
    return parseEnvFile(readFileSync(BOOTSTRAP_ENV, "utf8"));
  } catch (err) {
    result.errors.push(describeError(`bootstrap env ${BOOTSTRAP_ENV}`, err));
    return {};
  }
}

/** Step 1: the scenario config from OpenBao KV v2 `secret/cross-service/config`. */
async function readConfig(settings: Settings, result: ScenarioResult, secrets: string[]): Promise<ScenarioConfig> {
  if (settings.openbaoToken === undefined) {
    result.errors.push("openbao: GROW_OPENBAO_TOKEN is not set in the bootstrap env");
    return FALLBACK_CONFIG;
  }
  const client = new OpenBaoClient({ url: settings.openbaoUrl, token: settings.openbaoToken, ...CALL_TIMEOUTS });
  try {
    const secret = await client.kvV2(OPENBAO_MOUNT).read(OPENBAO_PATH);
    const config = parseScenarioConfig(secret.data);
    result.checks.openbaoConfig = true;
    return config;
  } catch (err) {
    result.errors.push(describeError(`openbao read ${OPENBAO_MOUNT}/${OPENBAO_PATH}`, err, secrets));
    return FALLBACK_CONFIG;
  } finally {
    await client.close().catch(() => undefined);
  }
}

/** Flushes one log client and reports lost records. */
async function flushLogs(name: string, client: LogClientLike, lastError: () => unknown, result: ScenarioResult, secrets: string[]): Promise<void> {
  try {
    await client.flush(FLUSH_TIMEOUT_MS);
  } catch (err) {
    result.errors.push(describeError(`${name} log flush`, err, secrets));
    return;
  }
  const stats = client.stats();
  if (stats.failed > 0 || stats.dropped > 0) {
    const cause = lastError();
    const detail = `${stats.failed} failed, ${stats.dropped} dropped`;
    result.errors.push(
      cause === undefined ? `${name} log export: ${detail}` : describeError(`${name} log export (${detail})`, cause, secrets),
    );
  }
}

/** Runs one read-back wait; returns null (and records the error) when it does not succeed. */
async function readBack<T>(
  name: string,
  settings: Settings,
  result: ScenarioResult,
  secrets: string[],
  attempt: (remainingMs: number) => Promise<T>,
): Promise<T | null> {
  try {
    return await retryUntil(settings.timeoutMs, settings.intervalMs, attempt);
  } catch (err) {
    result.errors.push(describeError(name, err, secrets));
    return null;
  }
}

async function run(result: ScenarioResult): Promise<void> {
  const bootstrap = readBootstrap(result);
  const settings = resolveSettings(process.env, bootstrap);
  result.lang = settings.lang;
  result.runId = settings.runId;
  const secrets = knownSecrets(settings);
  activeSecrets = secrets;

  const config = await readConfig(settings, result, secrets);
  const serviceName = serviceNameFor(config, settings.lang);
  result.serviceName = serviceName;
  const message = messageFor(config, settings.runId);
  const attributes = { run: settings.runId, lang: settings.lang };

  // Step 2: tracing through the collector (OTLP http/protobuf, always_on).
  const tracing = initTracing(
    {
      serviceName,
      sampler: "always_on",
      protocol: "http/protobuf",
      endpoint: settings.collectorUrl,
    },
    { collector: { url: settings.collectorUrl }, env: false },
  );

  // Step 3: the two log clients.
  if (settings.openobserveUser === undefined || settings.openobservePassword === undefined) {
    result.errors.push("openobserve: GROW_OPENOBSERVE_USERNAME / GROW_OPENOBSERVE_PASSWORD missing in the bootstrap env");
  }
  const openobserve = new OpenObserveClient({
    url: settings.openobserveUrl,
    org: settings.openobserveOrg,
    ...(settings.openobserveUser === undefined ? {} : { user: settings.openobserveUser }),
    ...(settings.openobservePassword === undefined ? {} : { password: settings.openobservePassword }),
    stream: config.logStream,
    ...CALL_TIMEOUTS,
  });
  const allowedLabels = [...DEFAULT_ALLOWED_LABELS, RUN_LABEL];
  const loki = new LokiClient({ url: settings.lokiUrl, allowedLabels, ...CALL_TIMEOUTS });
  const jaeger = new JaegerClient({ url: settings.jaegerUrl, ...CALL_TIMEOUTS });
  const tempo = new TempoClient({ url: settings.tempoUrl, ...CALL_TIMEOUTS });

  try {
    let ooError: unknown;
    let lokiError: unknown;
    const ooLogs = openobserve.logClient({
      stream: config.logStream,
      resource: { "service.name": serviceName },
      batch: { onError: (err: unknown) => { ooError = err; } },
    });
    const lokiLogs = loki.logClient({
      resource: { "service.name": serviceName, [RUN_LABEL]: settings.runId },
      allowedLabels,
      batch: { onError: (err: unknown) => { lokiError = err; } },
    });

    // Step 4: root span with a child span that logs to both clients.
    const tracer = tracing.tracer("cross-service-scenario");
    let emittedTraceId: string | null = null;
    try {
      await withSpan(
        ROOT_SPAN,
        async (root) => {
          emittedTraceId = root.spanContext().traceId;
          root.setAttribute("scenario.run", settings.runId);
          root.setAttribute("scenario.lang", settings.lang);
          await withSpan(
            CHILD_SPAN,
            async () => {
              const record = {
                message,
                attributes,
                ...(currentTraceId() === null ? {} : { traceId: currentTraceId() as string }),
                ...(currentSpanId() === null ? {} : { spanId: currentSpanId() as string }),
              };
              ooLogs.send(record);
              lokiLogs.send(record);
            },
            { tracer },
          );
        },
        { tracer, root: true },
      );
    } catch (err) {
      result.errors.push(describeError("emit spans and logs", err, secrets));
    }
    result.traceId = emittedTraceId;

    // Step 5: end, flush and shut tracing down; flush both log clients.
    try {
      await tracing.forceFlush(FLUSH_TIMEOUT_MS);
    } catch (err) {
      result.errors.push(describeError("tracing forceFlush", err, secrets));
    }
    try {
      await tracing.shutdown();
    } catch (err) {
      result.errors.push(describeError("tracing shutdown", err, secrets));
    }
    await flushLogs("openobserve", ooLogs, () => ooError, result, secrets);
    await flushLogs("loki", lokiLogs, () => lokiError, result, secrets);

    if (emittedTraceId === null) return;
    const traceId: string = emittedTraceId;

    // Step 6: read every signal back (in parallel, each within the scenario timeout).
    const wait = { intervalMs: settings.intervalMs };
    const ooQuery = openobserveQuery(openobserve.config.stream, settings.runId);
    const [ooRecord, lokiRecord, jaegerTrace, tempoTrace] = await Promise.all([
      readBack("openobserve waitForLog", settings, result, secrets, (timeoutMs) =>
        openobserve.logQuery(config.logStream).waitForLog(ooQuery, {
          ...wait,
          timeoutMs,
          predicate: (r) => r.body.includes(settings.runId),
        }),
      ),
      readBack("loki waitForLog", settings, result, secrets, (timeoutMs) =>
        loki.logQueryClient().waitForLog(lokiQuery(settings.runId), {
          ...wait,
          timeoutMs,
          predicate: (r) => r.body.includes(settings.runId),
        }),
      ),
      readBack("jaeger waitForTrace", settings, result, secrets, (timeoutMs) =>
        jaeger.query.waitForTrace(traceId, { ...wait, timeoutMs, minSpans: 2 }),
      ),
      readBack("tempo waitForTrace", settings, result, secrets, (timeoutMs) =>
        tempo.query.waitForTrace(traceId, { ...wait, timeoutMs, minSpans: 2 }),
      ),
    ]);

    const both = [ROOT_SPAN, CHILD_SPAN];
    result.checks.openobserveLog = ooRecord !== null && ooRecord.body === message;
    result.checks.lokiLog = lokiRecord !== null && lokiRecord.body === message;
    result.checks.jaegerTrace = traceHasSpans(jaegerTrace, both);
    result.checks.tempoTrace = traceHasSpans(tempoTrace, both);
    result.checks.logTraceCorrelation = correlated(traceId, ooRecord, lokiRecord, jaegerTrace, tempoTrace);
    if (ooRecord !== null && !result.checks.openobserveLog) result.errors.push("openobserve: record body differs from the sent message");
    if (lokiRecord !== null && !result.checks.lokiLog) result.errors.push("loki: record body differs from the sent message");
    if (jaegerTrace !== null && !result.checks.jaegerTrace) result.errors.push(`jaeger: trace lacks span "${ROOT_SPAN}" or "${CHILD_SPAN}"`);
    if (tempoTrace !== null && !result.checks.tempoTrace) result.errors.push(`tempo: trace lacks span "${ROOT_SPAN}" or "${CHILD_SPAN}"`);
    if (ooRecord !== null && lokiRecord !== null && jaegerTrace !== null && tempoTrace !== null && !result.checks.logTraceCorrelation) {
      result.errors.push(
        `correlation: emitted ${traceId}, openobserve ${ooRecord.traceId ?? "none"}, loki ${lokiRecord.traceId ?? "none"}, ` +
          `jaeger ${jaegerTrace.traceId}, tempo ${tempoTrace.traceId}`,
      );
    }
  } finally {
    await tracing.shutdown().catch(() => undefined);
    for (const client of [openobserve, loki, jaeger, tempo]) {
      await client.close().catch((err: unknown) => {
        result.errors.push(describeError("close client", err, secrets));
      });
    }
  }
}

async function main(): Promise<void> {
  // The packages' retry and poll sleeps use unref'd timers, so a script whose only pending work
  // is such a sleep would exit early (code 13, "unsettled top-level await"). Hold the event loop
  // open until the result is printed.
  const keepAlive = setInterval(() => undefined, 1_000);
  const result = emptyResult(process.env.SCENARIO_LANG ?? "typescript", process.env.SCENARIO_RUN_ID ?? "", packageVersions());
  try {
    await run(result);
  } catch (err) {
    result.errors.push(describeError("scenario", err, activeSecrets));
  }
  finalize(result);
  clearInterval(keepAlive);
  // Write the line and exit only once it is flushed (stdout may be a pipe).
  process.stdout.write(`${resultLine(result)}\n`, () => process.exit(result.ok ? 0 : 1));
}

await main();
