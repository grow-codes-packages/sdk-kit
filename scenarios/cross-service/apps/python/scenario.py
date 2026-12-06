"""Pure helpers of the cross-service scenario app (stdlib only, no I/O, no SDK imports).

They are unit tested in ``tests/test_scenario.py`` without the stack or the published packages.
"""

from __future__ import annotations

import json
import random
import re
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, TypeVar

T = TypeVar("T")

#: The six published packages the scenario uses (service keys, contract order).
PACKAGE_KEYS: tuple[str, ...] = (
    "openbao",
    "openobserve",
    "grafana-loki",
    "opentelemetry-collector",
    "jaeger",
    "grafana-tempo",
)

#: Names of the checks in the SCENARIO_RESULT line (contract order).
CHECK_NAMES: tuple[str, ...] = (
    "openbaoConfig",
    "openobserveLog",
    "lokiLog",
    "jaegerTrace",
    "tempoTrace",
    "logTraceCorrelation",
)

ROOT_SPAN = "cross-service-scenario"
CHILD_SPAN = "emit-logs"
OPENBAO_MOUNT = "secret"
OPENBAO_PATH = "cross-service/config"

_RUN_ID = re.compile(r"^[0-9a-f]{12}$")
_TRACE_ID = re.compile(r"^[0-9a-f]{32}$")
_STREAM = re.compile(r"^[a-z0-9_]+$")
_ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_MAX_ERROR = 600


@dataclass(frozen=True)
class ScenarioConfig:
    """The values read from OpenBao ``secret/cross-service/config``."""

    service_prefix: str
    log_stream: str
    greeting: str


#: Values used when OpenBao cannot be read (the run still fails: ``openbaoConfig`` stays false).
FALLBACK_CONFIG = ScenarioConfig("cross-service", "cross_service", "hello-from-openbao")


@dataclass(frozen=True)
class Settings:
    """Endpoints, credentials and timing of one scenario run. ``repr`` hides credentials."""

    lang: str
    run_id: str
    openbao_url: str
    openobserve_url: str
    openobserve_org: str
    loki_url: str
    collector_url: str
    jaeger_url: str
    tempo_url: str
    timeout_s: float
    interval_s: float
    openbao_token: str | None = field(default=None, repr=False)
    openobserve_user: str | None = None
    openobserve_password: str | None = field(default=None, repr=False)

    def known_secrets(self) -> list[str]:
        """Every credential value (for redacting error texts)."""
        return [v for v in (self.openbao_token, self.openobserve_password) if v]


class LogRecordLike(Protocol):
    """Minimal view of a normalized log record (SPEC section 4)."""

    body: str
    trace_id: str | None


class TraceLike(Protocol):
    """Minimal view of a normalized trace (SPEC section 5)."""

    trace_id: str
    spans: Sequence[Any]


def parse_env_file(text: str) -> dict[str, str]:
    """Parse ``KEY=value`` lines (the bootstrap env file).

    Blank lines and ``#`` comments are skipped, an optional ``export`` prefix is allowed and one
    level of matching quotes is removed. Later keys win.
    """
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not _ENV_KEY.match(key):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] in "'\"" and value[-1] == value[0]:
            value = value[1:-1]
        out[key] = value
    return out


def _non_empty(value: str | None) -> str | None:
    return value.strip() if value is not None and value.strip() else None


def _positive(raw: str | None, default: float, name: str) -> float:
    text = _non_empty(raw)
    if text is None:
        return default
    try:
        value = float(text)
    except ValueError:
        raise ValueError(f"{name} must be a positive number") from None
    if not value > 0 or value == float("inf"):
        raise ValueError(f"{name} must be a positive number")
    return value


def new_run_id(rng: random.Random | None = None) -> str:
    """A fresh 12 lower-hex run id (used only when SCENARIO_RUN_ID is unset)."""
    source = rng or random.SystemRandom()
    return "".join(source.choice("0123456789abcdef") for _ in range(12))


def resolve_settings(
    env: Mapping[str, str],
    bootstrap: Mapping[str, str],
    rng: random.Random | None = None,
) -> Settings:
    """Settings from the process environment (URLs, lang, run id) and the bootstrap file.

    A credential in the process environment wins over the file. Raises ``ValueError`` for an
    invalid SCENARIO_RUN_ID or timing value.
    """
    run_id = _non_empty(env.get("SCENARIO_RUN_ID")) or new_run_id(rng)
    if not _RUN_ID.match(run_id):
        raise ValueError("SCENARIO_RUN_ID must be 12 lower-case hex characters")

    def get(name: str, default: str) -> str:
        return _non_empty(env.get(name)) or default

    def secret(name: str) -> str | None:
        return _non_empty(env.get(name)) or _non_empty(bootstrap.get(name))

    return Settings(
        lang=get("SCENARIO_LANG", "python"),
        run_id=run_id,
        openbao_url=get("GROW_OPENBAO_URL", "http://openbao:8200"),
        openobserve_url=get("GROW_OPENOBSERVE_URL", "http://openobserve:5080"),
        openobserve_org=get("GROW_OPENOBSERVE_ORG", "default"),
        loki_url=get("GROW_GRAFANA_LOKI_URL", "http://loki:3100"),
        collector_url=get("GROW_OPENTELEMETRY_COLLECTOR_URL", "http://otel-collector:4318"),
        jaeger_url=get("GROW_JAEGER_URL", "http://jaeger:16686"),
        tempo_url=get("GROW_GRAFANA_TEMPO_URL", "http://tempo:3200"),
        timeout_s=_positive(env.get("SCENARIO_TIMEOUT_S"), 90.0, "SCENARIO_TIMEOUT_S"),
        interval_s=_positive(env.get("SCENARIO_INTERVAL_S"), 2.0, "SCENARIO_INTERVAL_S"),
        openbao_token=secret("GROW_OPENBAO_TOKEN"),
        openobserve_user=secret("GROW_OPENOBSERVE_USERNAME"),
        openobserve_password=secret("GROW_OPENOBSERVE_PASSWORD"),
    )


def parse_scenario_config(data: Mapping[str, Any]) -> ScenarioConfig:
    """Read the scenario fields from the OpenBao KV data; ``ValueError`` names a missing field."""

    def get(name: str) -> str:
        value = data.get(name)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f'{OPENBAO_MOUNT}/{OPENBAO_PATH} has no string field "{name}"')
        return value.strip()

    return ScenarioConfig(get("service_name_prefix"), get("log_stream"), get("greeting"))


def service_name_for(config: ScenarioConfig, lang: str) -> str:
    """``<prefix>-<lang>`` (contract)."""
    return f"{config.service_prefix}-{lang}"


def message_for(config: ScenarioConfig, run_id: str) -> str:
    """The log message ``<greeting> <runId>``."""
    return f"{config.greeting} {run_id}"


def openobserve_query(stream: str, run_id: str) -> str:
    """OpenObserve SQL that finds the run's record in the stream."""
    if not _STREAM.match(stream):
        raise ValueError(f'invalid OpenObserve stream name "{stream}"')
    if not _RUN_ID.match(run_id):
        raise ValueError("invalid run id")
    return f"SELECT * FROM \"{stream}\" WHERE run = '{run_id}' ORDER BY _timestamp DESC"


def loki_query(run_id: str) -> str:
    """LogQL stream selector for the run (``scenario_run`` is an index label)."""
    if not _RUN_ID.match(run_id):
        raise ValueError("invalid run id")
    return f'{{scenario_run="{run_id}"}}'


def trace_has_spans(trace: TraceLike | None, names: Iterable[str]) -> bool:
    """True when the trace holds a span for every name."""
    if trace is None:
        return False
    seen = {getattr(s, "name", None) for s in trace.spans}
    return all(n in seen for n in names)


def correlated(
    emitted_trace_id: str | None,
    openobserve: LogRecordLike | None,
    loki: LogRecordLike | None,
    jaeger: TraceLike | None,
    tempo: TraceLike | None,
) -> bool:
    """The ``logTraceCorrelation`` rule.

    Both log records carry the emitted trace id, both traces have that id and contain both
    span names.
    """
    if emitted_trace_id is None or not _TRACE_ID.match(emitted_trace_id):
        return False
    ids = [
        openobserve.trace_id if openobserve else None,
        loki.trace_id if loki else None,
        jaeger.trace_id if jaeger else None,
        tempo.trace_id if tempo else None,
    ]
    if not all(isinstance(i, str) and i.lower() == emitted_trace_id for i in ids):
        return False
    both = (ROOT_SPAN, CHILD_SPAN)
    return trace_has_spans(jaeger, both) and trace_has_spans(tempo, both)


@dataclass
class ScenarioResult:
    """The SCENARIO_RESULT payload."""

    lang: str
    run_id: str
    versions: dict[str, str]
    service_name: str = ""
    trace_id: str | None = None
    checks: dict[str, bool] = field(default_factory=lambda: dict.fromkeys(CHECK_NAMES, False))
    errors: list[str] = field(default_factory=list)
    ok: bool = False

    def finalize(self) -> ScenarioResult:
        """Set ``ok``: every check passed and no error was recorded."""
        self.ok = all(self.checks.get(n, False) for n in CHECK_NAMES) and not self.errors
        return self

    def to_json(self) -> dict[str, Any]:
        """The contract's camelCase JSON object (fixed key order)."""
        return {
            "lang": self.lang,
            "runId": self.run_id,
            "serviceName": self.service_name,
            "traceId": self.trace_id,
            "versions": dict(self.versions),
            "checks": {n: bool(self.checks.get(n, False)) for n in CHECK_NAMES},
            "errors": list(self.errors),
            "ok": self.ok,
        }

    def line(self) -> str:
        """The single stdout line (contract)."""
        return "SCENARIO_RESULT " + json.dumps(self.to_json(), separators=(",", ":"))


def describe_error(step: str, err: BaseException | str, secrets: Iterable[str] = ()) -> str:
    """One-line error text ``<step>: <Name>: <message>`` (+ causes), secrets redacted, capped."""
    parts: list[str] = []
    current: BaseException | str | None = err
    depth = 0
    while current is not None and depth < 3:
        if isinstance(current, BaseException):
            code = getattr(current, "code", None)
            name = type(current).__name__
            label = f"{name}[{code}]" if isinstance(code, str) and code else name
            parts.append(f"{label}: {current}")
            current = current.__cause__ or current.__context__
        else:
            parts.append(str(current))
            current = None
        depth += 1
    text = " ".join(f"{step}: {' <- '.join(parts)}".split())
    for value in secrets:
        if value:
            text = text.replace(value, "[REDACTED]")
    return text if len(text) <= _MAX_ERROR else text[: _MAX_ERROR - 3] + "..."


def retry_until(
    timeout_s: float,
    interval_s: float,
    attempt: Callable[[float], T],
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> T:
    """Call ``attempt(remaining_s)`` until it returns or the deadline passes.

    The packages' ``wait_for_*`` helpers stop at the first request error (for example a stream or
    trace store that is not ready yet), so the scenario retries them with the remaining budget and
    re-raises the last error at the deadline.
    """
    deadline = clock() + timeout_s
    while True:
        remaining = deadline - clock()
        try:
            return attempt(max(remaining, 0.001))
        except Exception:
            left = deadline - clock()
            if left <= 0:
                raise
            sleep(min(interval_s, left))
