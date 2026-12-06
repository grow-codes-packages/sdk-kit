// Pure helpers of the cross-service scenario app (no I/O, no SDK imports) so they can be unit
// tested with `node --test` without the stack or the published packages.

/** The six published packages the scenario uses, keyed by service key. */
export const PACKAGE_KEYS = [
  "openbao",
  "openobserve",
  "grafana-loki",
  "opentelemetry-collector",
  "jaeger",
  "grafana-tempo",
] as const;

export type PackageKey = (typeof PACKAGE_KEYS)[number];

/** Names of the checks in the SCENARIO_RESULT line, in contract order. */
export const CHECK_NAMES = [
  "openbaoConfig",
  "openobserveLog",
  "lokiLog",
  "jaegerTrace",
  "tempoTrace",
  "logTraceCorrelation",
] as const;

export type CheckName = (typeof CHECK_NAMES)[number];

/** Root and child span names (contract). */
export const ROOT_SPAN = "cross-service-scenario";
export const CHILD_SPAN = "emit-logs";

/** OpenBao location of the scenario config (KV v2). */
export const OPENBAO_MOUNT = "secret";
export const OPENBAO_PATH = "cross-service/config";

/** Values used when OpenBao cannot be read (the run still fails: `openbaoConfig` stays false). */
export const FALLBACK_CONFIG: ScenarioConfig = Object.freeze({
  servicePrefix: "cross-service",
  logStream: "cross_service",
  greeting: "hello-from-openbao",
});

export interface ScenarioConfig {
  servicePrefix: string;
  logStream: string;
  greeting: string;
}

export interface Settings {
  lang: string;
  runId: string;
  openbaoUrl: string;
  openbaoToken?: string;
  openobserveUrl: string;
  openobserveOrg: string;
  openobserveUser?: string;
  openobservePassword?: string;
  lokiUrl: string;
  collectorUrl: string;
  jaegerUrl: string;
  tempoUrl: string;
  timeoutMs: number;
  intervalMs: number;
}

export interface ScenarioResult {
  lang: string;
  runId: string;
  serviceName: string;
  traceId: string | null;
  versions: Record<PackageKey, string>;
  checks: Record<CheckName, boolean>;
  errors: string[];
  ok: boolean;
}

/** Minimal view of a normalized log record (SPEC section 4). */
export interface LogRecordLike {
  body: string;
  traceId?: string;
  spanId?: string;
}

/** Minimal view of a normalized trace (SPEC section 5). */
export interface TraceLike {
  traceId: string;
  spans: readonly { name: string; traceId?: string }[];
}

const RUN_ID = /^[0-9a-f]{12}$/;

/**
 * Parses `KEY=value` lines (the bootstrap env file). Blank lines and `#` comments are skipped, an
 * optional `export ` prefix is allowed and one level of matching single or double quotes is
 * removed. Later keys win.
 */
export function parseEnvFile(text: string): Record<string, string> {
  const out: Record<string, string> = {};
  for (const raw of text.split(/\r?\n/)) {
    let line = raw.trim();
    if (line === "" || line.startsWith("#")) continue;
    if (line.startsWith("export ")) line = line.slice("export ".length).trim();
    const eq = line.indexOf("=");
    if (eq <= 0) continue;
    const key = line.slice(0, eq).trim();
    if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(key)) continue;
    let value = line.slice(eq + 1).trim();
    if (value.length >= 2) {
      const first = value[0];
      if ((first === '"' || first === "'") && value.endsWith(first)) value = value.slice(1, -1);
    }
    out[key] = value;
  }
  return out;
}

function nonEmpty(value: string | undefined): string | undefined {
  return value === undefined || value.trim() === "" ? undefined : value.trim();
}

function positiveNumber(raw: string | undefined, fallback: number, name: string): number {
  const text = nonEmpty(raw);
  if (text === undefined) return fallback;
  const value = Number(text);
  if (!Number.isFinite(value) || value <= 0) throw new Error(`${name} must be a positive number`);
  return value;
}

/** A fresh 12 lower-hex run id (used only when SCENARIO_RUN_ID is unset). */
export function newRunId(random: () => number = Math.random): string {
  let id = "";
  for (let i = 0; i < 12; i++) id += Math.floor(random() * 16).toString(16);
  return id;
}

/**
 * Builds the settings from the process environment (URLs, lang, run id) and the bootstrap env
 * file (credentials). A credential set in the process environment wins over the file. Throws when
 * SCENARIO_RUN_ID is set but is not 12 lower-hex characters.
 */
export function resolveSettings(
  env: Readonly<Record<string, string | undefined>>,
  bootstrap: Readonly<Record<string, string>>,
  random?: () => number,
): Settings {
  const runId = nonEmpty(env.SCENARIO_RUN_ID) ?? newRunId(random);
  if (!RUN_ID.test(runId)) throw new Error("SCENARIO_RUN_ID must be 12 lower-case hex characters");
  const secret = (name: string): string | undefined => nonEmpty(env[name]) ?? nonEmpty(bootstrap[name]);
  const settings: Settings = {
    lang: nonEmpty(env.SCENARIO_LANG) ?? "typescript",
    runId,
    openbaoUrl: nonEmpty(env.GROW_OPENBAO_URL) ?? "http://openbao:8200",
    openobserveUrl: nonEmpty(env.GROW_OPENOBSERVE_URL) ?? "http://openobserve:5080",
    openobserveOrg: nonEmpty(env.GROW_OPENOBSERVE_ORG) ?? "default",
    lokiUrl: nonEmpty(env.GROW_GRAFANA_LOKI_URL) ?? "http://loki:3100",
    collectorUrl: nonEmpty(env.GROW_OPENTELEMETRY_COLLECTOR_URL) ?? "http://otel-collector:4318",
    jaegerUrl: nonEmpty(env.GROW_JAEGER_URL) ?? "http://jaeger:16686",
    tempoUrl: nonEmpty(env.GROW_GRAFANA_TEMPO_URL) ?? "http://tempo:3200",
    timeoutMs: positiveNumber(env.SCENARIO_TIMEOUT_S, 90, "SCENARIO_TIMEOUT_S") * 1000,
    intervalMs: positiveNumber(env.SCENARIO_INTERVAL_S, 2, "SCENARIO_INTERVAL_S") * 1000,
  };
  const token = secret("GROW_OPENBAO_TOKEN");
  if (token !== undefined) settings.openbaoToken = token;
  const user = secret("GROW_OPENOBSERVE_USERNAME");
  if (user !== undefined) settings.openobserveUser = user;
  const password = secret("GROW_OPENOBSERVE_PASSWORD");
  if (password !== undefined) settings.openobservePassword = password;
  return settings;
}

/** Every credential value of the settings (for redacting error texts). */
export function knownSecrets(settings: Settings): string[] {
  return [settings.openbaoToken, settings.openobservePassword].filter(
    (v): v is string => v !== undefined && v.length > 0,
  );
}

/** Reads the scenario config fields from the OpenBao KV data; throws when a field is missing. */
export function parseScenarioConfig(data: Readonly<Record<string, unknown>>): ScenarioConfig {
  const field = (name: string): string => {
    const value = data[name];
    if (typeof value !== "string" || value.trim() === "") {
      throw new Error(`${OPENBAO_MOUNT}/${OPENBAO_PATH} has no string field "${name}"`);
    }
    return value.trim();
  };
  return {
    servicePrefix: field("service_name_prefix"),
    logStream: field("log_stream"),
    greeting: field("greeting"),
  };
}

/** `<prefix>-<lang>` (contract). */
export function serviceNameFor(config: ScenarioConfig, lang: string): string {
  return `${config.servicePrefix}-${lang}`;
}

/** The log message (`<greeting> <runId>`). */
export function messageFor(config: ScenarioConfig, runId: string): string {
  return `${config.greeting} ${runId}`;
}

/** OpenObserve SQL that finds the run's record in the stream. */
export function openobserveQuery(stream: string, runId: string): string {
  if (!/^[a-z0-9_]+$/.test(stream)) throw new Error(`invalid OpenObserve stream name "${stream}"`);
  if (!RUN_ID.test(runId)) throw new Error("invalid run id");
  return `SELECT * FROM "${stream}" WHERE run = '${runId}' ORDER BY _timestamp DESC`;
}

/** LogQL stream selector for the run (`scenario_run` is an index label). */
export function lokiQuery(runId: string): string {
  if (!RUN_ID.test(runId)) throw new Error("invalid run id");
  return `{scenario_run="${runId}"}`;
}

/** True when the trace holds a span for every name in `names`. */
export function traceHasSpans(trace: TraceLike | null | undefined, names: readonly string[]): boolean {
  if (trace == null) return false;
  const seen = new Set(trace.spans.map((s) => s.name));
  return names.every((n) => seen.has(n));
}

/**
 * The `logTraceCorrelation` rule: both log records carry the emitted trace id, both traces have
 * that id and contain both span names.
 */
export function correlated(
  emittedTraceId: string | null,
  openobserve: LogRecordLike | null,
  loki: LogRecordLike | null,
  jaeger: TraceLike | null,
  tempo: TraceLike | null,
): boolean {
  if (emittedTraceId === null || !/^[0-9a-f]{32}$/.test(emittedTraceId)) return false;
  const ids = [openobserve?.traceId, loki?.traceId, jaeger?.traceId, tempo?.traceId];
  if (!ids.every((id) => typeof id === "string" && id.toLowerCase() === emittedTraceId)) return false;
  return traceHasSpans(jaeger, [ROOT_SPAN, CHILD_SPAN]) && traceHasSpans(tempo, [ROOT_SPAN, CHILD_SPAN]);
}

/** A result with every check false and no errors yet. */
export function emptyResult(lang: string, runId: string, versions: Record<PackageKey, string>): ScenarioResult {
  const checks = Object.fromEntries(CHECK_NAMES.map((n) => [n, false])) as Record<CheckName, boolean>;
  return { lang, runId, serviceName: "", traceId: null, versions, checks, errors: [], ok: false };
}

/** Sets `ok`: every check passed and no error was recorded. */
export function finalize(result: ScenarioResult): ScenarioResult {
  result.ok = CHECK_NAMES.every((n) => result.checks[n]) && result.errors.length === 0;
  return result;
}

/** The single stdout line (contract). */
export function resultLine(result: ScenarioResult): string {
  return `SCENARIO_RESULT ${JSON.stringify(result)}`;
}

/**
 * One-line error text for the result: `<step>: <Name>: <message>` (+ the cause), with every known
 * secret replaced by `[REDACTED]` and the length capped.
 */
export function describeError(step: string, err: unknown, secrets: readonly string[] = []): string {
  const parts: string[] = [];
  let current: unknown = err;
  for (let depth = 0; depth < 3 && current !== undefined && current !== null; depth++) {
    if (current instanceof Error) {
      const code = (current as { code?: unknown }).code;
      const label = typeof code === "string" && code !== "" ? `${current.name}[${code}]` : current.name;
      parts.push(`${label}: ${current.message}`);
      current = (current as { cause?: unknown }).cause;
    } else {
      parts.push(String(current));
      current = undefined;
    }
  }
  let text = `${step}: ${parts.join(" <- ")}`.replace(/\s+/g, " ").trim();
  for (const s of secrets) {
    if (s.length > 0) text = text.split(s).join("[REDACTED]");
  }
  return text.length > 600 ? `${text.slice(0, 597)}...` : text;
}

/** Waits `ms` milliseconds. */
export function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

/**
 * Runs `attempt(remainingMs)` until it resolves or the deadline passes. The packages' `waitFor*`
 * helpers stop at the first request error (for example a stream or trace store that is not ready
 * yet), so the scenario retries them with the remaining budget and keeps the last error.
 */
export async function retryUntil<T>(
  timeoutMs: number,
  intervalMs: number,
  attempt: (remainingMs: number) => Promise<T>,
  now: () => number = Date.now,
  wait: (ms: number) => Promise<void> = sleep,
): Promise<T> {
  const deadline = now() + timeoutMs;
  for (;;) {
    const remaining = deadline - now();
    try {
      return await attempt(Math.max(remaining, 1));
    } catch (err) {
      const left = deadline - now();
      if (left <= 0) throw err;
      await wait(Math.min(intervalMs, left));
    }
  }
}
