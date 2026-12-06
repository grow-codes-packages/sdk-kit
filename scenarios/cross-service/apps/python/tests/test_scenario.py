"""Unit tests of the scenario helpers (stdlib unittest; no stack, no published packages).

Run from apps/python: ``python -m unittest discover -s tests`` (or pytest).
"""

from __future__ import annotations

import json
import random
import sys
import unittest
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scenario import (
    CHECK_NAMES,
    CHILD_SPAN,
    ROOT_SPAN,
    ScenarioResult,
    correlated,
    describe_error,
    loki_query,
    message_for,
    new_run_id,
    openobserve_query,
    parse_env_file,
    parse_scenario_config,
    resolve_settings,
    retry_until,
    service_name_for,
    trace_has_spans,
)

TRACE = "0123456789abcdef0123456789abcdef"
VERSIONS = dict.fromkeys(
    ("openbao", "openobserve", "grafana-loki", "opentelemetry-collector", "jaeger", "grafana-tempo"),
    "0.2.0",
)


@dataclass
class Span:
    name: str


@dataclass
class Trace:
    trace_id: str
    spans: list[Span]


@dataclass
class Record:
    body: str
    trace_id: str | None


BOTH = [Span(ROOT_SPAN), Span(CHILD_SPAN)]


class ParseEnvFileTest(unittest.TestCase):
    def test_lines_quotes_export_comments(self) -> None:
        text = "# c\n\nGROW_OPENBAO_TOKEN=root\nexport A='x y'\nB=\"q\"\nC=a=b\n bad\n1X=no\nC=last\r\n"
        self.assertEqual(
            parse_env_file(text), {"GROW_OPENBAO_TOKEN": "root", "A": "x y", "B": "q", "C": "last"}
        )


class ResolveSettingsTest(unittest.TestCase):
    def test_defaults_and_bootstrap_credentials(self) -> None:
        s = resolve_settings(
            {"SCENARIO_RUN_ID": "0123456789ab", "SCENARIO_LANG": "python"},
            {
                "GROW_OPENBAO_TOKEN": "t0k",
                "GROW_OPENOBSERVE_USERNAME": "u@x",
                "GROW_OPENOBSERVE_PASSWORD": "pw",
            },
        )
        self.assertEqual(s.openbao_url, "http://openbao:8200")
        self.assertEqual(s.collector_url, "http://otel-collector:4318")
        self.assertEqual(s.openobserve_org, "default")
        self.assertEqual((s.timeout_s, s.interval_s), (90.0, 2.0))
        self.assertEqual(s.known_secrets(), ["t0k", "pw"])
        self.assertNotIn("t0k", repr(s))
        self.assertNotIn("pw'", repr(s))

    def test_process_env_wins_and_timing(self) -> None:
        s = resolve_settings(
            {
                "SCENARIO_RUN_ID": "abcdefabcdef",
                "GROW_OPENBAO_TOKEN": "env",
                "SCENARIO_TIMEOUT_S": "5",
                "SCENARIO_INTERVAL_S": "0.5",
            },
            {"GROW_OPENBAO_TOKEN": "file"},
        )
        self.assertEqual(s.openbao_token, "env")
        self.assertEqual((s.timeout_s, s.interval_s), (5.0, 0.5))
        self.assertIsNone(s.openobserve_password)

    def test_run_id_and_invalid_values(self) -> None:
        self.assertRegex(resolve_settings({}, {}).run_id, r"^[0-9a-f]{12}$")
        self.assertRegex(new_run_id(random.Random(1)), r"^[0-9a-f]{12}$")
        with self.assertRaisesRegex(ValueError, "SCENARIO_RUN_ID"):
            resolve_settings({"SCENARIO_RUN_ID": "XYZ"}, {})
        for bad in ("-1", "0", "nan", "inf", "abc"):
            with self.assertRaisesRegex(ValueError, "SCENARIO_TIMEOUT_S"):
                resolve_settings({"SCENARIO_TIMEOUT_S": bad}, {})


class ConfigTest(unittest.TestCase):
    def test_fields(self) -> None:
        c = parse_scenario_config(
            {"service_name_prefix": "cross-service", "log_stream": "cross_service", "greeting": "hi"}
        )
        self.assertEqual(service_name_for(c, "python"), "cross-service-python")
        self.assertEqual(message_for(c, "0123456789ab"), "hi 0123456789ab")

    def test_missing_field(self) -> None:
        with self.assertRaisesRegex(ValueError, '"greeting"'):
            parse_scenario_config({"service_name_prefix": "p", "log_stream": "s", "greeting": 3})


class QueryTest(unittest.TestCase):
    def test_queries(self) -> None:
        self.assertEqual(
            openobserve_query("cross_service", "0123456789ab"),
            "SELECT * FROM \"cross_service\" WHERE run = '0123456789ab' ORDER BY _timestamp DESC",
        )
        self.assertEqual(loki_query("0123456789ab"), '{scenario_run="0123456789ab"}')
        with self.assertRaises(ValueError):
            openobserve_query('bad"name', "0123456789ab")
        with self.assertRaises(ValueError):
            openobserve_query("ok", "x' OR 1=1")
        with self.assertRaises(ValueError):
            loki_query('"}')


class CorrelationTest(unittest.TestCase):
    def test_pass(self) -> None:
        trace = Trace(TRACE, BOTH)
        self.assertTrue(trace_has_spans(trace, (ROOT_SPAN, CHILD_SPAN)))
        self.assertTrue(correlated(TRACE, Record("b", TRACE), Record("b", TRACE.upper()), trace, trace))

    def test_fail(self) -> None:
        trace = Trace(TRACE, BOTH)
        log = Record("b", TRACE)
        self.assertFalse(correlated(None, log, log, trace, trace))
        self.assertFalse(correlated("short", log, log, trace, trace))
        self.assertFalse(correlated(TRACE, None, log, trace, trace))
        self.assertFalse(correlated(TRACE, Record("b", None), log, trace, trace))
        self.assertFalse(correlated(TRACE, log, log, Trace("f" * 32, BOTH), trace))
        self.assertFalse(correlated(TRACE, log, log, trace, Trace(TRACE, [Span(ROOT_SPAN)])))
        self.assertFalse(trace_has_spans(None, (ROOT_SPAN,)))


class ResultTest(unittest.TestCase):
    def test_ok_and_line(self) -> None:
        r = ScenarioResult(lang="python", run_id="0123456789ab", versions=VERSIONS)
        self.assertFalse(r.finalize().ok)
        for name in CHECK_NAMES:
            r.checks[name] = True
        self.assertTrue(r.finalize().ok)
        r.errors.append("x")
        self.assertFalse(r.finalize().ok)
        line = r.line()
        self.assertTrue(line.startswith("SCENARIO_RESULT {"))
        self.assertNotIn("\n", line)
        payload = json.loads(line[len("SCENARIO_RESULT ") :])
        self.assertEqual(
            list(payload),
            ["lang", "runId", "serviceName", "traceId", "versions", "checks", "errors", "ok"],
        )
        self.assertEqual(list(payload["checks"]), list(CHECK_NAMES))


class DescribeErrorTest(unittest.TestCase):
    def test_redaction_causes_cap(self) -> None:
        class CodedError(Exception):
            code = "AUTH"

        try:
            try:
                raise ValueError("inner s3cr3t")
            except ValueError as inner:
                raise CodedError("token s3cr3t rejected") from inner
        except CodedError as err:
            text = describe_error("openbao", err, ["s3cr3t"])
        self.assertEqual(
            text, "openbao: CodedError[AUTH]: token [REDACTED] rejected <- ValueError: inner [REDACTED]"
        )
        self.assertEqual(describe_error("x", "plain"), "x: plain")
        self.assertLessEqual(len(describe_error("x", RuntimeError("a" * 2000))), 600)


class RetryUntilTest(unittest.TestCase):
    def test_retries_until_success(self) -> None:
        now = [0.0]
        calls = [0]

        def attempt(_remaining: float) -> str:
            calls[0] += 1
            if calls[0] < 3:
                raise RuntimeError("not yet")
            return "done"

        def sleep(s: float) -> None:
            now[0] += s

        self.assertEqual(retry_until(10.0, 1.0, attempt, lambda: now[0], sleep), "done")
        self.assertEqual((calls[0], now[0]), (3, 2.0))

    def test_reraises_after_deadline(self) -> None:
        now = [0.0]

        def attempt(remaining: float) -> str:
            raise RuntimeError(f"left {remaining}")

        def sleep(s: float) -> None:
            now[0] += s

        with self.assertRaisesRegex(RuntimeError, r"left 0\.001"):
            retry_until(3.0, 2.0, attempt, lambda: now[0], sleep)


if __name__ == "__main__":
    unittest.main()
