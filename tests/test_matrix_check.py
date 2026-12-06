"""Offline tests of scripts/matrix_check.py (network and Docker are replaced by fakes)."""

from __future__ import annotations

import base64
import datetime as dt
import importlib.util
import io
import json
import sys
import zipfile
from pathlib import Path
from types import ModuleType
from typing import Any, ClassVar

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "matrix_check.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("matrix_check", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["matrix_check"] = module  # dataclasses resolve the module by name
    spec.loader.exec_module(module)
    return module


mc = _load()
TEMPLATE_README = (REPO_ROOT / "template" / "common" / "README.md").read_text(encoding="utf-8")
SERVICES = mc.load_services(REPO_ROOT / "spec" / "services.json")


# ---------------------------------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("99.3% | branches 97.4%", {"lines": 99.3, "branches": 97.4}),  # TypeScript / Python / Java
        ("99.0%", {"lines": 99.0}),  # Go statements
        ("97.5% | regions 96.3%", {"lines": 97.5, "regions": 96.3}),  # Rust lines + regions
        ("statements 91%", {"lines": 91.0}),
        ("unknown", {}),
        ("", {}),
    ],
)
def test_parse_coverage_message(message: str, expected: dict[str, float]) -> None:
    assert mc.parse_coverage_message(message) == expected


def test_parse_coverage_summary_skips_null_metrics() -> None:
    text = json.dumps(
        {"lines": {"pct": 97.53}, "branches": None, "regions": {"pct": 96.33}, "functions": {"pct": 95.0}}
    )
    assert mc.parse_coverage_summary(text) == {"lines": 97.53, "regions": 96.33}


@pytest.mark.parametrize(
    ("lang", "metrics", "status", "fragment"),
    [
        (
            "typescript",
            {"lines": (99.4, "badge"), "branches": (97.2, "badge")},
            "pass",
            "branches 97.2% (badge)",
        ),
        ("python", {"lines": (99.0, "badge"), "branches": (89.9, "badge")}, "fail", "below 90%: branches"),
        ("java", {"lines": (95.0, "badge")}, "fail", "missing: branches"),
        ("go", {"lines": (99.0, "badge")}, "pass", "statements 99.0%"),
        ("go", {"lines": (80.0, "badge")}, "fail", "below 90%: statements"),
        ("rust", {"lines": (97.5, "badge"), "regions": (96.3, "artifact run 1")}, "pass", "regions 96.3%"),
        ("rust", {"lines": (97.5, "badge")}, "fail", "missing: regions"),
        ("rust", {}, "fail", "missing: lines, regions"),
    ],
)
def test_evaluate_coverage(lang: str, metrics: dict[str, Any], status: str, fragment: str) -> None:
    got_status, detail = mc.evaluate_coverage(lang, metrics)
    assert got_status == status
    assert fragment in detail


@pytest.mark.parametrize(
    ("lang", "tag"),
    [
        ("typescript", "typescript-v1.0.0"),
        ("rust", "rust-v1.0.0"),
        ("go", "go/v1.0.0"),
        ("python", "python-v1.0.0"),
        ("java", "java-v1.0.0"),
    ],
)
def test_release_tag(lang: str, tag: str) -> None:
    assert mc.release_tag(lang, "1.0.0") == tag


def test_registry_urls() -> None:
    svc = SERVICES["grafana-loki"]
    assert mc.registry_url(svc, "typescript") == "https://registry.npmjs.org/@grow-codes%2Fgrafana-loki"
    assert mc.registry_url(svc, "rust") == "https://crates.io/api/v1/crates/grow-grafana-loki"
    assert (
        mc.registry_url(svc, "go")
        == "https://proxy.golang.org/github.com/grow-codes-packages/grafana-loki/go/@v/list"
    )
    assert mc.registry_url(svc, "python") == "https://pypi.org/pypi/grow-grafana-loki/json"
    assert mc.registry_url(svc, "java") == (
        "https://repo1.maven.org/maven2/codes/grow/packages/grafana-loki/maven-metadata.xml"
    )


def test_version_parsers() -> None:
    npm = json.dumps({"versions": {"0.1.0": {}, "0.2.0": {}}, "dist-tags": {"latest": "0.2.0"}})
    assert mc.parse_npm_versions(npm) == ["0.1.0", "0.2.0"]
    assert mc.parse_npm_versions(json.dumps({"versions": []})) == []
    crates = json.dumps({"versions": [{"num": "0.2.0", "yanked": False}, {"num": "0.1.0", "yanked": True}]})
    assert mc.parse_crates_versions(crates) == ["0.2.0"]
    pypi = json.dumps(
        {
            "releases": {
                "0.1.0": [{"yanked": True}],
                "0.2.0": [{"yanked": False}, {"yanked": True}],
                "0.3.0": [],
            }
        }
    )
    assert mc.parse_pypi_versions(pypi) == ["0.2.0"]
    assert mc.parse_go_versions("v0.1.0\nv0.2.0\n\n") == ["0.1.0", "0.2.0"]
    maven = (
        '<?xml version="1.0"?><metadata><versioning><latest>0.2.0</latest>'
        "<versions><version>0.1.0</version><version>0.2.0</version><version> </version></versions>"
        "</versioning></metadata>"
    )
    assert mc.parse_maven_versions(maven) == ["0.1.0", "0.2.0"]


def test_sort_versions_numeric() -> None:
    assert mc.sort_versions(["0.10.0", "0.2.0", "0.2.0", "1.0.0-rc.1", "0.0.0-stage"]) == [
        "0.0.0-stage",
        "0.2.0",
        "0.10.0",
        "1.0.0-rc.1",
    ]


def test_readme_headings_and_missing_sections() -> None:
    required = mc.readme_headings(TEMPLATE_README)
    assert required[0] == "Contents"
    assert "About Grow Codes" in required
    assert len(required) == 13
    readme = "# X\n\n" + "\n".join(f"## {h}\n\ntext\n" for h in required)
    assert mc.missing_sections(readme, TEMPLATE_README) == []
    fenced = readme.replace("## Security\n", "```md\n## Security\n```\n")
    assert mc.missing_sections(fenced, TEMPLATE_README) == ["Security"]
    assert mc.readme_headings("## Title ##\n### Sub\n##NoSpace\n") == ["Title"]


def test_readme_images_groups_by_language_and_handles_links() -> None:
    readme = "\n".join(
        [
            "[![CI](https://ci/badge.svg)](https://ci)",
            '![Logo](docs/assets/logo.svg "the logo")',
            "| Language | Package | Coverage |",
            "| - | - | - |",
            "| TypeScript | [![npm](https://npm/badge)](https://npm) | [![c](https://cov/ts.json)](x) |",
            "| Python | [![PyPI](https://pypi/badge)](https://pypi) |",
            "| Elixir | ![e](https://elixir/badge) |",
            '<p><img alt="x" src="https://html/img.png"></p>',
            "![ref badge][rb] and ![rb][]",
            "[rb]: https://ref/badge.svg",
            "```",
            "![in code](https://code/ignored.svg)",
            "```",
            "[![CI](https://ci/badge.svg)](https://ci)",
        ]
    )
    images = mc.readme_images(readme)
    assert images[None] == [
        "https://ci/badge.svg",
        "docs/assets/logo.svg",
        "https://elixir/badge",
        "https://html/img.png",
        "https://ref/badge.svg",
    ]
    assert images["typescript"] == ["https://npm/badge", "https://cov/ts.json"]
    assert images["python"] == ["https://pypi/badge"]
    assert "rust" not in images


def test_template_readme_images_cover_every_language() -> None:
    images = mc.readme_images(TEMPLATE_README)
    for lang in mc.LANGS:
        assert any("coverage-" + lang in url for url in images[lang]), lang
    assert len(images[None]) == 5


def test_badge_ok() -> None:
    svg = '<svg aria-label="coverage typescript: 99.4%">'
    assert mc.badge_ok(mc.Response(200, svg.encode(), "image/svg+xml;charset=utf-8")) == (
        True,
        "image/svg+xml",
    )
    assert mc.badge_ok(mc.Response(200, b"{}", "application/json"))[0]
    assert mc.badge_ok(mc.Response(200, b"png", "image/png"))[0]
    bad = mc.badge_ok(
        mc.Response(200, b'<svg aria-label="pypi: package or version not found">', "image/svg+xml")
    )
    assert bad == (False, "badge says 'pypi: package or version not found'")
    assert mc.badge_ok(mc.Response(200, b"<html>", "text/html")) == (
        False,
        "HTTP 200 but content type text/html",
    )
    assert mc.badge_ok(mc.Response(200, b"", "")) == (False, "HTTP 200 but content type missing")
    assert mc.badge_ok(mc.Response(404)) == (False, "HTTP 404")
    assert mc.badge_ok(mc.Response(0, error="URLError: boom")) == (False, "no response (URLError: boom)")


def test_shields_fresh_url() -> None:
    assert mc.shields_fresh_url("https://img.shields.io/pypi/v/grow-jaeger", "N") == (
        "https://img.shields.io/pypi/v/grow-jaeger?matrix_check_fresh=N"
    )
    assert mc.shields_fresh_url("https://img.shields.io/github/v/release/o/r?sort=semver", "N") == (
        "https://img.shields.io/github/v/release/o/r?sort=semver&matrix_check_fresh=N"
    )
    assert mc.shields_fresh_url("https://ci/badge.svg", "N") is None


# ---- author ----------------------------------------------------------------------------------------


def test_author_package_json() -> None:
    assert mc.author_package_json(json.dumps({"author": "Grow Codes <opensource@grow.codes>"}))[0]
    assert mc.author_package_json(
        json.dumps({"author": {"name": "Grow Codes", "email": "opensource@grow.codes"}})
    )[0]
    ok, detail = mc.author_package_json(json.dumps({"name": "x"}))
    assert not ok
    assert detail == "package.json author: missing"
    assert not mc.author_package_json(json.dumps({"author": "Someone <a@b.c>"}))[0]


CARGO = """# header
[package]
name = "grow-x"
authors = [
  "Grow Codes <opensource@grow.codes>",
]

[dependencies]
authors = ["not this one"]
"""


def test_author_cargo_toml() -> None:
    ok, detail = mc.author_cargo_toml(CARGO)
    assert ok
    assert detail == "Cargo.toml authors: Grow Codes <opensource@grow.codes>"
    assert not mc.author_cargo_toml('[package]\nauthors = ["Other <o@x.y>"]\n')[0]
    assert mc.author_cargo_toml('[package]\nname = "x"\n') == (False, "Cargo.toml [package] authors missing")
    assert mc.author_cargo_toml('[package]\nauthors = ["unterminated"\n') == (
        False,
        "Cargo.toml [package] authors missing",
    )


def test_author_pyproject() -> None:
    good = (
        '[project]\nname = "grow-x"\nauthors = [{ name = "Grow Codes", email = "opensource@grow.codes" }]\n'
    )
    assert mc.author_pyproject(good) == (True, "pyproject authors: Grow Codes <opensource@grow.codes>")
    wrong_mail = '[project]\nauthors = [{ name = "Grow Codes", email = "x@grow.codes" }]\n'
    assert not mc.author_pyproject(wrong_mail)[0]
    assert mc.author_pyproject("[project]\nauthors = []\n") == (False, "pyproject authors: empty")
    assert mc.author_pyproject("[tool.x]\nauthors = []\n") == (False, "pyproject [project] authors missing")


POM = """<?xml version="1.0"?>
<project xmlns="http://maven.apache.org/POM/4.0.0">
  <organization><name>Grow Codes</name></organization>
  <developers>
    <developer><name>Somebody</name><email>opensource@grow.codes</email></developer>
  </developers>
</project>
"""


def test_author_pom() -> None:
    ok, detail = mc.author_pom(POM)
    assert ok
    assert detail == "pom developers: Somebody <opensource@grow.codes>; organization: Grow Codes"
    no_dev = "<project><organization><name>Grow Codes</name></organization></project>"
    assert mc.author_pom(no_dev) == (False, "pom developers: missing; organization: Grow Codes")
    other = "<project><developers><developer><name>A</name><email>opensource@grow.codes</email>"
    other += "</developer></developers></project>"
    assert not mc.author_pom(other)[0]


def test_author_go() -> None:
    ok, detail = mc.author_go({"NOTICE": "Copyright 2026 Grow Codes <opensource@grow.codes>"})
    assert ok
    assert detail.startswith("n/a-go: ")
    assert "NOTICE names Grow Codes and opensource@grow.codes" in detail
    ok, detail = mc.author_go({"go/LICENSE": "Copyright Grow Codes"})
    assert ok
    assert detail.endswith("go/LICENSE names Grow Codes")
    assert mc.author_go({"LICENSE": "Apache"}) == (
        False,
        "n/a-go: Go modules carry no author field; Grow Codes not named in LICENSE",
    )
    assert not mc.author_go({})[0]


# ---- install commands, gh output, misc -------------------------------------------------------------


def test_install_commands() -> None:
    svc = SERVICES["grafana-loki"]
    image, script = mc.install_command(svc, "typescript", "1.0.0", deep=False)
    assert image == "node:24-bookworm-slim"
    assert "npm install --no-audit --no-fund @grow-codes/grafana-loki@1.0.0" in script
    assert "import('@grow-codes/grafana-loki')" in script
    image, script = mc.install_command(svc, "rust", "1.0.0", deep=False)
    assert image == "rust:1.99-bookworm"
    assert "cargo add grow-grafana-loki@=1.0.0 && cargo fetch" in script
    assert "cargo check" not in script
    assert mc.install_command(svc, "rust", "1.0.0", deep=True)[1].endswith("cargo check")
    image, script = mc.install_command(svc, "go", "1.0.0", deep=False)
    assert image == "golang:1.26-bookworm"
    assert "go get github.com/grow-codes-packages/grafana-loki/go@v1.0.0" in script
    assert "go build" in mc.install_command(svc, "go", "1.0.0", deep=True)[1]
    image, script = mc.install_command(svc, "python", "1.0.0", deep=False)
    assert image == "python:3.13-slim-bookworm"
    assert '"grow-grafana-loki==1.0.0"' in script
    assert "import grow_grafana_loki" in script
    assert mc.install_command(svc, "python", "1.0.0", deep=True)[1].endswith("pip check")
    image, script = mc.install_command(svc, "java", "1.0.0", deep=False)
    assert image == "maven:3.10-eclipse-temurin-21"
    assert "-Dartifact=codes.grow.packages:grafana-loki:1.0.0" in script


def test_parse_gh_include() -> None:
    out = b'HTTP/2.0 404 Not Found\nContent-Type: application/json; charset=utf-8\r\nX: y\r\n\r\n{"m":1}'
    response = mc.parse_gh_include(out)
    assert response.status == 404
    assert response.json() == {"m": 1}
    assert response.content_type == "application/json; charset=utf-8"
    assert mc.parse_gh_include(b"HTTP/2.0 204 No Content\n").status == 204
    assert mc.parse_gh_include(b"", b"gh: Not Found (HTTP 404)").status == 404
    assert mc.parse_gh_include(b"", b"error connecting").status == 0


def test_split_list_and_misc() -> None:
    assert mc.split_list(" a b,c  a ") == ["a", "b", "c"]
    assert mc.split_list("") == []
    assert mc.utc_stamp(dt.datetime(2026, 12, 6, 1, 2, 3, tzinfo=dt.timezone.utc)) == "20261206T010203Z"
    assert mc.Response(0).describe() == "no response (network error)"
    file_answer = json.dumps({"type": "file", "content": base64.b64encode(b"hi").decode()}).encode()
    assert mc.b64_content(mc.Response(200, file_answer)) == "hi"
    assert mc.b64_content(mc.Response(200, b"[]")) is None
    assert mc.b64_content(mc.Response(404)) is None


def test_service_defaults() -> None:
    svc = mc.Service.from_json({"key": "new-thing"})
    assert svc.key_snake == "new_thing"
    assert svc.npm == "@grow-codes/new-thing"
    assert svc.py_import == "grow_new_thing"
    assert svc.go_module == "github.com/grow-codes-packages/new-thing/go"
    assert svc.maven == "codes.grow.packages:new-thing"


# ---- summary, exit code, markdown ------------------------------------------------------------------


def _row(key: str, lang: str, statuses: dict[str, str] | None = None) -> Any:
    row = mc.Row(key, lang, "1.0.0")
    for cid in mc.CHECK_IDS:
        status = (statuses or {}).get(cid, "pass")
        row.checks[cid] = mc.Check(status, f"{cid} detail\nsecond line")
    return row


def test_summary_and_exit_code() -> None:
    good = _row("a", "go")
    skipped = _row("a", "rust", {"install": "skip"})
    failed = _row("b", "java", {"registry": "fail"})
    assert good.passed
    assert not skipped.passed
    assert not failed.passed
    assert mc.summarize([good, skipped, failed]) == {"packages": 3, "passed": 1}
    assert mc.exit_code([good]) == 0
    assert mc.exit_code([good, skipped]) == 1
    assert mc.exit_code([good, failed]) == 1
    assert mc.exit_code([]) == 1
    missing = mc.Row("c", "go", None)
    assert not missing.passed


def test_render_markdown_and_report() -> None:
    rows = [_row("a", "go"), _row("b", "java", {"registry": "fail", "install": "skip"})]
    text = mc.render_markdown(
        rows, {"generatedAt": "T", "sdkKitCommit": "abcdef1234567890", "version": "auto"}
    )
    assert "| key | lang | version | ci_main | coverage |" in text
    assert "| a | go | 1.0.0 | ok | ok | ok | ok | ok | ok | ok | ok | ok | ok | ok | yes |" in text
    assert "| b | java | 1.0.0 | ok | ok | ok | ok | FAIL | skip |" in text
    assert "**1/2 packages pass every check**" in text
    assert "- `b` java 1.0.0 · `registry`: registry detail second line" in text
    assert "Skipped (counts as not passing): `install`." in text
    assert "`abcdef123456`" in text
    clean = mc.render_markdown([_row("a", "go")], {})
    assert "## Failures\n\nNone.\n" in clean
    report = mc.build_report(rows, "T", "sha")
    assert report["summary"] == {"packages": 2, "passed": 1}
    assert report["rows"][1]["checks"]["registry"] == {
        "status": "fail",
        "detail": "registry detail\nsecond line",
    }
    assert report["rows"][1]["pass"] is False
    assert set(report) == {"generatedAt", "sdkKitCommit", "rows", "summary"}


# ---------------------------------------------------------------------------------------------------
# End to end with fake network and Docker
# ---------------------------------------------------------------------------------------------------


def _contents(text: str) -> mc.Response:
    body = {"type": "file", "content": base64.b64encode(text.encode()).decode()}
    return mc.Response(200, json.dumps(body).encode(), "application/json")


def _json(data: Any) -> mc.Response:
    return mc.Response(200, json.dumps(data).encode(), "application/json")


def _zip(summary: dict[str, Any]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("summary.json", json.dumps(summary))
    return buffer.getvalue()


PACKAGE_JSON = json.dumps({"author": "Grow Codes <opensource@grow.codes>"})
PYPROJECT = '[project]\nauthors = [{ name = "Grow Codes", email = "opensource@grow.codes" }]\n'
POM_GOOD = POM.replace("Somebody", "Grow Codes")


class FakeNet(mc.Net):
    """Serves one healthy repository ('openbao'); tests break single answers."""

    def __init__(self, key: str = "openbao") -> None:
        super().__init__(attempts=1, backoff=0)
        self.key = key
        repo = f"repos/grow-codes-packages/{key}"
        ver = "0.2.0"
        readme = TEMPLATE_README.replace("__KEY__", key)
        jobs = [{"name": "check / sdk-kit check", "conclusion": "success"}]
        for lang in mc.LANGS:
            jobs.append({"name": f"{lang} / {lang} (a)", "conclusion": "success"})
            jobs.append({"name": f"docker ({lang}) / docker ({lang})", "conclusion": "success"})
        self.gh: dict[str, mc.Response] = {
            f"{repo}/contents/.release-please-manifest.json?ref=main": _contents(
                json.dumps(dict.fromkeys(mc.LANGS, ver))
            ),
            f"{repo}/actions/workflows/ci.yml/runs?branch=main&status=completed&per_page=1": _json(
                {"workflow_runs": [{"id": 7, "conclusion": "success", "head_sha": "abcdef0123"}]}
            ),
            f"{repo}/actions/runs/7/jobs?per_page=100&page=1": _json({"jobs": jobs}),
            f"{repo}/actions/runs/7/artifacts?per_page=100": _json(
                {"artifacts": [{"name": "coverage-rust", "id": 99, "expired": False}]}
            ),
            f"{repo}/contents/README.md?ref=main": _contents(readme),
            f"{repo}/contents?ref=main": _json(
                [{"name": n, "type": "file"} for n in ("LICENSE", "NOTICE", "AGENTS.md", "README.md")]
            ),
            f"{repo}/contents/skills?ref=main": _json([{"name": f"{key}-sdk", "type": "dir"}]),
            f"{repo}/contents/skills/{key}-sdk?ref=main": _json([{"name": "SKILL.md", "type": "file"}]),
            f"{repo}/contents/typescript/package.json?ref=main": _contents(PACKAGE_JSON),
            f"{repo}/contents/rust/Cargo.toml?ref=main": _contents(CARGO),
            f"{repo}/contents/python/pyproject.toml?ref=main": _contents(PYPROJECT),
            f"{repo}/contents/java/pom.xml?ref=main": _contents(POM_GOOD),
            f"{repo}/contents/NOTICE?ref=main": _contents(
                "Copyright 2026 Grow Codes <opensource@grow.codes>"
            ),
        }
        for lang in mc.LANGS:
            tag = mc.release_tag(lang, ver)
            self.gh[f"{repo}/releases/tags/{tag}"] = _json({"name": f"{lang}: v{ver}", "draft": False})
        self.bytes = {f"{repo}/actions/artifacts/99/zip": mc.Response(200, _zip({"regions": {"pct": 95.0}}))}
        svc = SERVICES[key]
        svg = mc.Response(200, b'<svg aria-label="ok: 1">', "image/svg+xml")
        self.urls: dict[str, mc.Response] = {
            mc.registry_url(svc, "typescript"): _json({"versions": {ver: {}}}),
            mc.registry_url(svc, "rust"): _json({"versions": [{"num": ver, "yanked": False}]}),
            mc.registry_url(svc, "go"): mc.Response(200, f"v{ver}\n".encode(), "text/plain"),
            mc.registry_url(svc, "python"): _json({"releases": {ver: [{"yanked": False}]}}),
            mc.registry_url(svc, "java"): mc.Response(
                200,
                f"<metadata><versions><version>{ver}</version></versions></metadata>".encode(),
                "text/xml",
            ),
            f"https://grow-codes-packages.github.io/{key}/": mc.Response(200, b"<html>", "text/html"),
        }
        for lang in mc.LANGS:
            message = {"go": "99.0%", "rust": "97.5%"}.get(lang, "99.0% | branches 95.0%")
            self.urls[f"https://grow-codes-packages.github.io/{key}/badges/coverage-{lang}.json"] = _json(
                {"message": message}
            )
        for urls in mc.readme_images(readme).values():
            for url in urls:
                self.urls.setdefault(url, svg)
        self.calls: list[str] = []

    def http_get(self, url: str) -> mc.Response:
        self.calls.append(url)
        return self.urls.get(url, mc.Response(404))

    def gh_api(self, path: str) -> mc.Response:
        self.calls.append(path)
        return self.gh.get(path, mc.Response(404))

    def gh_bytes(self, path: str) -> mc.Response:
        self.calls.append(path)
        return self.bytes.get(path, mc.Response(404))


class FakeDocker(mc.Docker):
    def __init__(self, returncode: int = 0) -> None:
        self.returncode = returncode
        self.runs: list[tuple[str, str]] = []

    def run(self, image: str, script: str, name: str, env: dict[str, str], timeout: float) -> Any:
        self.runs.append((image, script))
        assert name.startswith("matrix-check-")
        assert env["CARGO_BUILD_JOBS"] == "4"
        return mc.DockerResult(self.returncode, "line one\nline two\n")


NOW = dt.datetime(2026, 12, 6, 12, 0, 0, tzinfo=dt.timezone.utc)


def _run(
    tmp_path: Path, argv: list[str], net: Any, docker: Any | None = None
) -> tuple[int, dict[str, Any], str]:
    out = tmp_path / "out"
    code = mc.main(
        [*argv, "--out", str(out), "--quiet", "--lock-dir", str(tmp_path / "no-locks")],
        net=net,
        docker=docker or FakeDocker(),
        now=NOW,
        commit="c0ffee",
    )
    report = json.loads((out / "matrix.json").read_text()) if (out / "matrix.json").exists() else {}
    markdown = (out / "matrix.md").read_text() if (out / "matrix.md").exists() else ""
    return code, report, markdown


def test_end_to_end_all_green(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    docker = FakeDocker()
    code, report, markdown = _run(tmp_path, ["--keys", "openbao"], FakeNet(), docker)
    assert code == 0, markdown
    assert report["summary"] == {"packages": 5, "passed": 5}
    assert report["generatedAt"] == "2026-12-06T12:00:00Z"
    assert report["sdkKitCommit"] == "c0ffee"
    assert [r["lang"] for r in report["rows"]] == list(mc.LANGS)
    rust = report["rows"][1]
    assert rust["checks"]["coverage"]["detail"] == "lines 97.5% (badge), regions 95.0% (artifact run 7)"
    assert rust["checks"]["author"]["status"] == "pass"
    assert report["rows"][2]["checks"]["author"]["detail"].startswith("n/a-go")
    assert len(docker.runs) == 5
    assert (tmp_path / "out" / "logs" / "install-openbao-python.log").exists()
    assert "**5/5 packages pass every check**" in capsys.readouterr().out


NOT_FOUND_SVG = mc.Response(200, b'<svg aria-label="pypi: package or version not found">', "image/svg+xml")


def _python_shields_badge(net: FakeNet) -> str:
    readme = TEMPLATE_README.replace("__KEY__", net.key)
    return str(next(u for u in mc.readme_images(readme)["python"] if "img.shields.io/pypi" in u))


def test_badges_stale_shields_cache_passes_with_note(tmp_path: Path) -> None:
    net = FakeNet()
    url = _python_shields_badge(net)
    net.urls[url] = NOT_FOUND_SVG
    fresh = mc.shields_fresh_url(url, "20261206T120000Z")
    assert fresh is not None
    net.urls[fresh] = mc.Response(200, b'<svg aria-label="pypi: v0.2.0">', "image/svg+xml")
    code, report, _ = _run(tmp_path, ["--keys", "openbao", "--langs", "python"], net)
    assert code == 0
    detail = report["rows"][0]["checks"]["badges"]["detail"]
    assert report["rows"][0]["checks"]["badges"]["status"] == "pass"
    assert f"stale: {url} (badge says 'pypi: package or version not found' in the shields.io cache" in detail
    assert net.calls.count(fresh) == 1


def test_badges_not_found_after_uncached_fetch_fails(tmp_path: Path) -> None:
    net = FakeNet()
    url = _python_shields_badge(net)
    net.urls[url] = NOT_FOUND_SVG
    fresh = mc.shields_fresh_url(url, "20261206T120000Z")
    assert fresh is not None
    net.urls[fresh] = NOT_FOUND_SVG
    code, report, _ = _run(tmp_path, ["--keys", "openbao", "--langs", "python", "--skip-install"], net)
    assert code == 1
    detail = report["rows"][0]["checks"]["badges"]["detail"]
    assert detail.startswith("1/")
    assert "uncached fetch: badge says 'pypi: package or version not found'" in detail


def test_end_to_end_failures(tmp_path: Path) -> None:
    net = FakeNet()
    repo = "repos/grow-codes-packages/openbao"
    svc = SERVICES["openbao"]
    net.urls[mc.registry_url(svc, "python")] = mc.Response(404)
    net.gh[f"{repo}/actions/runs/7/jobs?per_page=100&page=1"] = _json(
        {
            "jobs": [
                {"name": "java / java (21)", "conclusion": "failure"},
                {"name": "docker (java) / docker (java)", "conclusion": "failure"},
            ]
        }
    )
    net.gh[f"{repo}/actions/runs/7/artifacts?per_page=100"] = _json(
        {"artifacts": [{"name": "coverage-rust", "id": 99, "expired": True}]}
    )
    code, report, markdown = _run(
        tmp_path, ["--keys", "openbao", "--langs", "rust python java"], net, FakeDocker(1)
    )
    assert code == 1
    rows = {r["lang"]: r for r in report["rows"]}
    assert rows["python"]["checks"]["registry"]["status"] == "fail"
    assert "not on PyPI (HTTP 404" in rows["python"]["checks"]["registry"]["detail"]
    assert rows["java"]["checks"]["ci_main"]["detail"].endswith("not success: java / java (21)=failure")
    assert rows["java"]["checks"]["docker_integration"]["status"] == "fail"
    assert rows["python"]["checks"]["docker_integration"]["detail"].startswith("run 7: no job")
    assert "missing: regions" in rows["rust"]["checks"]["coverage"]["detail"]
    assert "expired" in rows["rust"]["checks"]["coverage"]["detail"]
    assert "exit 1" in rows["rust"]["checks"]["install"]["detail"]
    assert "line one / line two" in rows["rust"]["checks"]["install"]["detail"]
    assert "**0/3 packages pass every check**" in markdown


def test_end_to_end_skip_install_and_given_version(tmp_path: Path) -> None:
    docker = FakeDocker()
    code, report, _ = _run(
        tmp_path,
        ["--keys", "openbao", "--langs", "go", "--version", "9.9.9", "--skip-install"],
        FakeNet(),
        docker,
    )
    assert code == 1
    row = report["rows"][0]
    assert row["version"] == "9.9.9"
    assert row["checks"]["install"] == {"status": "skip", "detail": "--skip-install"}
    assert row["checks"]["github_release"]["detail"].startswith("no GitHub release for tag go/v9.9.9")
    assert row["checks"]["registry"]["detail"] == "9.9.9 not listed on Go proxy (listed: 0.2.0)"
    assert docker.runs == []


def test_end_to_end_repo_broken(tmp_path: Path) -> None:
    net = FakeNet()
    net.gh = {}  # nothing on GitHub: no manifest, CI, README, files
    net.urls = {}
    code, report, _ = _run(tmp_path, ["--keys", "openbao", "--langs", "typescript go"], net)
    assert code == 1
    checks = report["rows"][0]["checks"]
    assert checks["ci_main"]["detail"] == "ci.yml runs: HTTP 404"
    assert checks["registry"]["detail"].startswith("version unknown: no .release-please-manifest.json")
    assert checks["install"]["detail"].startswith("version unknown")
    assert checks["readme_sections"]["detail"] == "README.md not readable on main"
    assert checks["badges"]["detail"] == "README.md not readable on main"
    assert checks["repo_files"]["detail"] == "repository root not readable"
    assert checks["author"]["detail"] == "typescript/package.json not readable on main"
    assert "badge HTTP 404" in checks["coverage"]["detail"]
    assert report["rows"][1]["checks"]["author"]["status"] == "fail"


def test_end_to_end_partial_repo(tmp_path: Path) -> None:
    net = FakeNet()
    repo = "repos/grow-codes-packages/openbao"
    net.gh[f"{repo}/contents/README.md?ref=main"] = _contents(
        "# x\n\n## Contents\n\n![logo](docs/logo.svg)\n"
    )
    net.gh[f"{repo}/contents?ref=main"] = _json([{"name": "LICENSE", "type": "file"}])
    net.gh[f"{repo}/contents/skills?ref=main"] = _json([{"name": "a", "type": "dir"}])
    net.gh[f"{repo}/contents/skills/a?ref=main"] = _json([])
    net.gh[f"{repo}/releases/tags/java-v0.2.0"] = _json({"draft": True})
    net.gh[f"{repo}/contents/java/pom.xml?ref=main"] = _contents("<project>")
    net.gh[f"{repo}/contents/.release-please-manifest.json?ref=main"] = _contents(
        '{"java": "0.2.0", "go": "x"}'
    )
    code, report, _ = _run(tmp_path, ["--keys", "openbao", "--langs", "go java", "--skip-install"], net)
    assert code == 1
    go, java = report["rows"]
    assert go["version"] is None
    assert "no version for 'go'" in go["checks"]["github_release"]["detail"]
    assert java["checks"]["github_release"]["detail"] == "release java-v0.2.0 is a draft"
    assert java["checks"]["readme_sections"]["detail"].startswith(
        "missing sections: Supported service version"
    )
    assert java["checks"]["badges"]["detail"] == "1/1 badge(s) broken: docs/logo.svg (missing in repo)"
    assert java["checks"]["repo_files"]["detail"] == "missing: NOTICE, AGENTS.md, skills/a/SKILL.md"
    assert java["checks"]["author"]["detail"].startswith("java/pom.xml unreadable")


def test_usage_errors(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    for argv in (
        ["--keys", "nope"],
        ["--langs", "cobol"],
        ["--langs", ""],
        ["--version", "latest"],
        ["--jobs", "0"],
        ["--install-jobs", "5"],
    ):
        assert mc.main([*argv, "--out", str(tmp_path / "x")], net=FakeNet(), docker=FakeDocker()) == 2
    assert "unknown key(s): nope" in capsys.readouterr().err
    assert mc.main(["--services", str(tmp_path / "missing.json")]) == 2
    with pytest.raises(SystemExit) as exc:
        mc.main(["--jobs", "many"])
    assert exc.value.code == 2


def test_parse_options_defaults() -> None:
    options = mc.parse_options([], SERVICES, NOW)
    assert options.keys == list(SERVICES)
    assert options.langs == list(mc.LANGS)
    assert options.version == "auto"
    assert options.jobs == 8
    assert options.install_jobs == 2
    assert options.out == REPO_ROOT / "build" / "matrix-check" / "20261206T120000Z"
    ordered = mc.parse_options(["--langs", "java,go", "--keys", "jaeger openbao"], SERVICES, NOW)
    assert ordered.langs == ["go", "java"]
    assert ordered.keys == ["jaeger", "openbao"]


def test_docker_lock(tmp_path: Path) -> None:
    with mc.docker_lock(None) as name:
        assert name == "no lock"
    with mc.docker_lock(tmp_path / "missing") as name:
        assert name == "no lock"
    with mc.docker_lock(tmp_path) as first, mc.docker_lock(tmp_path) as second:
        assert first == "sdk-docker-1.lock"
        assert second == "sdk-docker-2.lock"
    with mc.docker_lock(tmp_path) as again:
        assert again == "sdk-docker-1.lock"


def test_memo_computes_once_and_reraises() -> None:
    memo = mc.Memo()
    calls: list[int] = []

    def compute() -> int:
        calls.append(1)
        return 42

    assert memo.get(("a",), compute) == 42
    assert memo.get(("a",), compute) == 42
    assert calls == [1]

    def boom() -> int:
        raise RuntimeError("x")

    with pytest.raises(RuntimeError):
        memo.get(("b",), boom)
    with pytest.raises(RuntimeError):
        memo.get(("b",), boom)


def test_net_http_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts: list[str] = []

    class Answer:
        status = 200
        headers: ClassVar[dict[str, str]] = {"Content-Type": "image/svg+xml"}

        def read(self) -> bytes:
            return b"<svg>"

        def __enter__(self) -> Answer:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    def fake_urlopen(request: Any, timeout: float) -> Answer:
        attempts.append(request.get_header("User-agent"))
        if len(attempts) < 3:
            raise mc.urllib.error.URLError("temporary")
        return Answer()

    monkeypatch.setattr(mc.urllib.request, "urlopen", fake_urlopen)
    response = mc.Net(backoff=0).http_get("https://example.invalid/badge.svg")
    assert response.status == 200
    assert attempts == [mc.USER_AGENT] * 3
    attempts.clear()

    def always_404(request: Any, timeout: float) -> Answer:
        attempts.append("x")
        raise mc.urllib.error.HTTPError(request.full_url, 404, "nf", None, io.BytesIO(b"{}"))

    monkeypatch.setattr(mc.urllib.request, "urlopen", always_404)
    assert mc.Net(backoff=0).http_get("https://example.invalid/").status == 404
    assert attempts == ["x"]


def test_net_gh_api_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    outputs = [
        (b"HTTP/2.0 502 Bad Gateway\nA: b\r\n\r\n", b""),
        (b'HTTP/2.0 200 OK\nContent-Type: application/json\r\n\r\n{"ok":true}', b""),
    ]

    class Proc:
        def __init__(self, stdout: bytes, stderr: bytes, code: int = 0) -> None:
            self.stdout, self.stderr, self.returncode = stdout, stderr, code

    def fake_run(cmd: list[str], **kwargs: Any) -> Proc:
        assert cmd[:3] == ["gh", "api", "-i"]
        return Proc(*outputs.pop(0))

    monkeypatch.setattr(mc.subprocess, "run", fake_run)
    assert mc.Net(backoff=0).gh_api("repos/x").json() == {"ok": True}

    def fake_bytes(cmd: list[str], **kwargs: Any) -> Proc:
        if cmd[-1] == "ok":
            return Proc(b"PK", b"")
        return Proc(b"", b"gh: Not Found (HTTP 404)", 1)

    monkeypatch.setattr(mc.subprocess, "run", fake_bytes)
    assert mc.Net(backoff=0).gh_bytes("ok").body == b"PK"
    assert mc.Net(backoff=0).gh_bytes("missing").status == 404
