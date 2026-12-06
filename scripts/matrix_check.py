#!/usr/bin/env python3
"""Matrix check: verify every published Grow Codes SDK package (service key x language).

For each (key, lang) row it checks, against the live public services, that

- ``ci_main``            the latest completed ``ci.yml`` run on ``main`` succeeded, lang jobs included
- ``coverage``           the published coverage badge (or CI artifact) shows every metric >= 90 %
- ``docker_integration`` the ``docker (<lang>) / docker (<lang>)`` job of that run succeeded
- ``github_release``     a GitHub release exists for the release tag of the version
- ``registry``           the version is listed by the public registry (npm, crates.io, Go proxy, PyPI, Maven)
- ``install``            the package installs in a fresh container (``--skip-install`` marks it ``skip``)
- ``pages``              the documentation site answers 200
- ``badges``             every README image URL answers 2xx with an image or shields JSON
- ``readme_sections``    the README has every ``## `` heading of ``template/common/README.md``
- ``repo_files``         ``LICENSE``, ``NOTICE``, ``AGENTS.md`` and ``skills/*/SKILL.md`` exist on main
- ``author``             the package metadata names Grow Codes <opensource@grow.codes>

and writes ``matrix.json`` + ``matrix.md`` (also printed). Exit code: 0 when every row passes,
1 when any row fails (a skipped check counts as not passing), 2 on a usage error.

Standard library only. GitHub is read through the authenticated ``gh`` CLI; fresh-container installs
run with ``docker run --rm`` under the shared ``sdk-docker-<1..4>.lock`` flock locks. See
docs/matrix-check.md.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import datetime as dt
import fcntl
import io
import json
import os
import random
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar

ORG = "grow-codes-packages"
LANGS: tuple[str, ...] = ("typescript", "rust", "go", "python", "java")
LANG_DISPLAY = {"typescript": "TypeScript", "rust": "Rust", "go": "Go", "python": "Python", "java": "Java"}
CHECK_IDS: tuple[str, ...] = (
    "ci_main",
    "coverage",
    "docker_integration",
    "github_release",
    "registry",
    "install",
    "pages",
    "badges",
    "readme_sections",
    "repo_files",
    "author",
)
COVERAGE_MIN = 90.0
#: Coverage metrics every language must report (Go reports statements, shown as "statements").
REQUIRED_METRICS: dict[str, tuple[str, ...]] = {
    "typescript": ("lines", "branches"),
    "rust": ("lines", "regions"),
    "go": ("lines",),
    "python": ("lines", "branches"),
    "java": ("lines", "branches"),
}
AUTHOR_NAME = "Grow Codes"
AUTHOR_EMAIL = "opensource@grow.codes"
USER_AGENT = "grow-sdk-matrix-check (opensource@grow.codes)"
INSTALL_IMAGES = {
    "typescript": "node:24-bookworm-slim",
    "rust": "rust:1.99-bookworm",
    "go": "golang:1.26-bookworm",
    "python": "python:3.13-slim-bookworm",
    "java": "maven:3.10-eclipse-temurin-21",
}
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.+-]+)?$")
HTTP_ATTEMPTS = 3
HTTP_TIMEOUT = 30.0
GH_TIMEOUT = 120.0
INSTALL_TIMEOUT = 900.0
DEEP_INSTALL_TIMEOUT = 1800.0
REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LOCK_DIR = Path.home() / "grow" / ".artifcats" / "locks"
#: Words shields.io puts into a badge that renders but could not resolve its data.
SHIELDS_ERROR_WORDS = ("not found", "invalid", "inaccessible")
#: Query parameter that makes a shields.io URL miss its CDN cache (shields ignores unknown ones).
SHIELDS_FRESH_PARAM = "matrix_check_fresh"

T = TypeVar("T")


class UsageError(Exception):
    """Bad command-line input (exit code 2)."""


# --------------------------------------------------------------------------------------------------
# Network and Docker access (small, injectable)
# --------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Response:
    """An HTTP or GitHub API answer; ``status`` 0 means no answer (network error)."""

    status: int
    body: bytes = b""
    content_type: str = ""
    error: str = ""

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))

    def describe(self) -> str:
        if self.status == 0:
            return f"no response ({self.error or 'network error'})"
        return f"HTTP {self.status}"


def _retryable(status: int) -> bool:
    return status in {0, 429} or status >= 500


class Net:
    """Real network access: urllib for public URLs, the ``gh`` CLI for the GitHub API."""

    def __init__(self, attempts: int = HTTP_ATTEMPTS, backoff: float = 1.0) -> None:
        self.attempts = attempts
        self.backoff = backoff

    def _sleep(self, attempt: int) -> None:
        time.sleep(self.backoff * (2**attempt) + random.uniform(0, 0.25 * self.backoff))

    def http_get(self, url: str) -> Response:
        """GET ``url`` (redirects followed) with up to ``attempts`` tries and exponential backoff."""
        last = Response(0, error="not attempted")
        for attempt in range(self.attempts):
            request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
            try:
                with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as answer:
                    last = Response(answer.status, answer.read(), answer.headers.get("Content-Type", ""))
            except urllib.error.HTTPError as exc:
                last = Response(
                    exc.code, exc.read(), exc.headers.get("Content-Type", "") if exc.headers else ""
                )
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last = Response(0, error=type(exc).__name__ + ": " + str(getattr(exc, "reason", exc)))
            if not _retryable(last.status):
                return last
            if attempt + 1 < self.attempts:
                self._sleep(attempt)
        return last

    def gh_api(self, path: str) -> Response:
        """``gh api -i <path>``: status + JSON body, retried on 5xx/429/transport errors."""
        last = Response(0, error="not attempted")
        for attempt in range(self.attempts):
            try:
                proc = subprocess.run(
                    ["gh", "api", "-i", path], capture_output=True, timeout=GH_TIMEOUT, check=False
                )
                last = parse_gh_include(proc.stdout, proc.stderr)
            except (OSError, subprocess.TimeoutExpired) as exc:
                last = Response(0, error=type(exc).__name__)
            if not _retryable(last.status):
                return last
            if attempt + 1 < self.attempts:
                self._sleep(attempt)
        return last

    def gh_bytes(self, path: str) -> Response:
        """``gh api <path>`` for a binary body (artifact zips); redirects are followed by gh."""
        last = Response(0, error="not attempted")
        for attempt in range(self.attempts):
            try:
                proc = subprocess.run(
                    ["gh", "api", path], capture_output=True, timeout=GH_TIMEOUT, check=False
                )
                if proc.returncode == 0:
                    return Response(200, proc.stdout)
                match = re.search(rb"HTTP (\d{3})", proc.stderr)
                last = Response(int(match.group(1)) if match else 0, error="gh api failed")
            except (OSError, subprocess.TimeoutExpired) as exc:
                last = Response(0, error=type(exc).__name__)
            if not _retryable(last.status):
                return last
            if attempt + 1 < self.attempts:
                self._sleep(attempt)
        return last


def parse_gh_include(stdout: bytes, stderr: bytes = b"") -> Response:
    """Parse ``gh api -i`` output: a status line, headers, a blank line and the body."""
    match = re.match(rb"HTTP/[\d.]+ (\d{3})[^\n]*\n", stdout)
    if not match:
        err = re.search(rb"HTTP (\d{3})", stderr)
        if err:
            return Response(int(err.group(1)), error="gh api failed")
        return Response(0, error="gh api gave no HTTP response")
    status = int(match.group(1))
    split = re.search(rb"\r?\n\r?\n", stdout[match.end() - 1 :])
    if split is None:
        return Response(status, b"")
    head = stdout[match.end() : match.end() - 1 + split.start()]
    body = stdout[match.end() - 1 + split.end() :]
    content_type = ""
    for line in head.decode("latin-1").splitlines():
        name, _, value = line.partition(":")
        if name.strip().lower() == "content-type":
            content_type = value.strip()
    return Response(status, body, content_type)


@dataclass(frozen=True)
class DockerResult:
    returncode: int
    output: str


class Docker:
    """Runs one throw-away container: ``docker run --rm <image> sh -c <script>``."""

    def run(self, image: str, script: str, name: str, env: dict[str, str], timeout: float) -> DockerResult:
        cmd = ["docker", "run", "--rm", "--name", name, "--cpus", "2"]
        for key, value in sorted(env.items()):
            cmd += ["-e", f"{key}={value}"]
        cmd += [image, "sh", "-c", script]
        try:
            proc = subprocess.run(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout, check=False
            )
        except subprocess.TimeoutExpired as exc:
            subprocess.run(["docker", "kill", name], capture_output=True, check=False)
            out = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else ""
            return DockerResult(124, out + f"\n[matrix-check] timed out after {int(timeout)} s\n")
        except OSError as exc:
            return DockerResult(127, f"[matrix-check] docker not available: {exc}\n")
        return DockerResult(proc.returncode, proc.stdout.decode("utf-8", errors="replace"))


@contextlib.contextmanager
def docker_lock(lock_dir: Path | None) -> Iterator[str]:
    """Hold one of ``sdk-docker-<1..4>.lock`` (try each without waiting, then wait on a random one).

    Mirrors the loop of the generated root Makefile. Without the lock directory, no lock is taken.
    """
    if lock_dir is None or not lock_dir.is_dir():
        yield "no lock"
        return
    paths = [lock_dir / f"sdk-docker-{n}.lock" for n in range(1, 5)]
    for path in paths:
        handle = path.open("a")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            continue
        try:
            yield path.name
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
            handle.close()
        return
    path = random.choice(paths)
    with path.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield path.name
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


# --------------------------------------------------------------------------------------------------
# Pure helpers (unit-tested offline)
# --------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Service:
    key: str
    key_snake: str
    npm: str
    crate: str
    pypi: str
    py_import: str
    go_module: str
    maven: str

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Service:
        key = str(data["key"])
        snake = str(data.get("keySnake") or key.replace("-", "_"))
        return cls(
            key=key,
            key_snake=snake,
            npm=str(data.get("npm") or f"@grow-codes/{key}"),
            crate=str(data.get("crate") or f"grow-{key}"),
            pypi=str(data.get("pypi") or f"grow-{key}"),
            py_import=str(data.get("pyImport") or f"grow_{snake}"),
            go_module=str(data.get("goModule") or f"github.com/{ORG}/{key}/go"),
            maven=str(data.get("maven") or f"codes.grow.packages:{key}"),
        )


def load_services(path: Path) -> dict[str, Service]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return {str(item["key"]): Service.from_json(item) for item in data}


def split_list(value: str) -> list[str]:
    """``"a b,c"`` -> ``["a", "b", "c"]`` (spaces or commas, order kept, duplicates dropped)."""
    out: list[str] = []
    for item in re.split(r"[\s,]+", value.strip()):
        if item and item not in out:
            out.append(item)
    return out


def release_tag(lang: str, version: str) -> str:
    """Release-please tag of a language package: ``go/v1.2.3`` for Go, ``<lang>-v1.2.3`` otherwise."""
    if lang == "go":
        return f"go/v{version}"
    return f"{lang}-v{version}"


def registry_url(service: Service, lang: str) -> str:
    if lang == "typescript":
        return "https://registry.npmjs.org/" + service.npm.replace("/", "%2F")
    if lang == "rust":
        return f"https://crates.io/api/v1/crates/{service.crate}"
    if lang == "go":
        return f"https://proxy.golang.org/{service.go_module.lower()}/@v/list"
    if lang == "python":
        return f"https://pypi.org/pypi/{service.pypi}/json"
    group, artifact = service.maven.split(":", 1)
    return f"https://repo1.maven.org/maven2/{group.replace('.', '/')}/{artifact}/maven-metadata.xml"


REGISTRY_NAME = {
    "typescript": "npm",
    "rust": "crates.io",
    "go": "Go proxy",
    "python": "PyPI",
    "java": "Maven Central",
}


def parse_npm_versions(body: str) -> list[str]:
    data = json.loads(body)
    versions = data.get("versions") or {}
    return list(versions) if isinstance(versions, dict) else []


def parse_crates_versions(body: str) -> list[str]:
    """Non-yanked versions of a crates.io crate."""
    data = json.loads(body)
    return [str(v["num"]) for v in data.get("versions") or [] if not v.get("yanked")]


def parse_pypi_versions(body: str) -> list[str]:
    """PyPI releases that have at least one file that is not yanked."""
    data = json.loads(body)
    out = []
    for version, files in (data.get("releases") or {}).items():
        if files and any(not f.get("yanked") for f in files):
            out.append(str(version))
    return out


def parse_go_versions(body: str) -> list[str]:
    """Go proxy ``@v/list`` (one ``vX.Y.Z`` per line) -> versions without the ``v``."""
    return [line.strip()[1:] for line in body.splitlines() if line.strip().startswith("v")]


def parse_maven_versions(body: str) -> list[str]:
    root = ET.fromstring(body)
    return [(el.text or "").strip() for el in root.iter("version") if (el.text or "").strip()]


VERSION_PARSERS: dict[str, Callable[[str], list[str]]] = {
    "typescript": parse_npm_versions,
    "rust": parse_crates_versions,
    "go": parse_go_versions,
    "python": parse_pypi_versions,
    "java": parse_maven_versions,
}


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(p) for p in re.findall(r"\d+", re.split(r"[-+]", version, maxsplit=1)[0])[:3])


def sort_versions(versions: Sequence[str]) -> list[str]:
    try:
        return sorted(set(versions), key=_version_key)
    except ValueError:  # pragma: no cover - defensive, findall gives digits only
        return sorted(set(versions))


def parse_coverage_message(message: str) -> dict[str, float]:
    """Badge message -> metrics: ``"99.3% | branches 97.4%"`` -> ``{"lines": 99.3, "branches": 97.4}``.

    The unlabelled first figure is lines (Go: statements); ``statements`` is read as lines.
    """
    out: dict[str, float] = {}
    for part in message.split("|"):
        match = re.fullmatch(r"\s*(?:([A-Za-z]+)\s+)?(\d+(?:\.\d+)?)\s*%\s*", part)
        if not match:
            continue
        label = (match.group(1) or "lines").lower()
        if label == "statements":
            label = "lines"
        out[label] = float(match.group(2))
    return out


def parse_coverage_summary(text: str) -> dict[str, float]:
    """``summary.json`` of a ``coverage-<lang>`` CI artifact -> metrics with a percentage."""
    data = json.loads(text)
    out: dict[str, float] = {}
    for metric in ("lines", "branches", "regions"):
        entry = data.get(metric)
        if isinstance(entry, dict) and entry.get("pct") is not None:
            out[metric] = float(entry["pct"])
    return out


def metric_label(lang: str, metric: str) -> str:
    return "statements" if lang == "go" and metric == "lines" else metric


def evaluate_coverage(lang: str, metrics: dict[str, tuple[float, str]]) -> tuple[str, str]:
    """Every required metric present and >= 90 % -> pass. ``metrics``: metric -> (pct, source)."""
    parts = []
    missing = []
    low = []
    for metric in REQUIRED_METRICS[lang]:
        if metric not in metrics:
            missing.append(metric_label(lang, metric))
            continue
        pct, source = metrics[metric]
        parts.append(f"{metric_label(lang, metric)} {pct:.1f}% ({source})")
        if pct < COVERAGE_MIN:
            low.append(metric_label(lang, metric))
    detail = ", ".join(parts)
    if missing:
        detail = (detail + "; " if detail else "") + "missing: " + ", ".join(missing)
    if low:
        detail += f"; below {COVERAGE_MIN:.0f}%: " + ", ".join(low)
    return ("fail" if missing or low else "pass"), detail


def _strip_fences(text: str) -> list[str]:
    lines = []
    fence = False
    for line in text.splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            fence = not fence
            continue
        if not fence:
            lines.append(line)
    return lines


def readme_headings(text: str) -> list[str]:
    """Second-level ATX headings (``## Title``) outside code fences, in order."""
    return [line[3:].strip().rstrip("#").strip() for line in _strip_fences(text) if line.startswith("## ")]


def missing_sections(readme: str, template: str) -> list[str]:
    present = set(readme_headings(readme))
    return [h for h in readme_headings(template) if h not in present]


_MD_IMAGE = re.compile(r"!\[[^\]]*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
_MD_REF_IMAGE = re.compile(r"!\[([^\]]*)\]\[([^\]]*)\]")
_MD_REF_DEF = re.compile(r"^\s{0,3}\[([^\]]+)\]:\s*<?(\S+?)>?(?:\s+.*)?$")
_HTML_IMG = re.compile(r"<img\b[^>]*?\bsrc\s*=\s*[\"']([^\"']+)[\"']", re.IGNORECASE)


def readme_images(text: str) -> dict[str | None, list[str]]:
    """Image URLs of a README, grouped by language.

    Images on a table row that starts with a language name (``| Python | ...``) belong to that
    language; every other image is common (key ``None``). Covers ``![alt](url)`` (also nested in a
    link), reference images ``![alt][ref]`` and HTML ``<img src>``.
    """
    lines = _strip_fences(text)
    refs: dict[str, str] = {}
    for line in lines:
        match = _MD_REF_DEF.match(line)
        if match:
            refs[match.group(1).strip().lower()] = match.group(2)
    by_display = {v.lower(): k for k, v in LANG_DISPLAY.items()}
    out: dict[str | None, list[str]] = {}
    for line in lines:
        urls = [m.group(1) for m in _MD_IMAGE.finditer(line)]
        for match in _MD_REF_IMAGE.finditer(line):
            ref = (match.group(2) or match.group(1)).strip().lower()
            if ref in refs:
                urls.append(refs[ref])
        urls += [m.group(1) for m in _HTML_IMG.finditer(line)]
        if not urls:
            continue
        lang: str | None = None
        row = re.match(r"^\s*\|\s*([^|]+?)\s*\|", line)
        if row:
            lang = by_display.get(row.group(1).strip().lower())
        bucket = out.setdefault(lang, [])
        for url in urls:
            if url not in bucket:
                bucket.append(url)
    return out


def badge_ok(response: Response) -> tuple[bool, str]:
    """2xx with an image or JSON content type; shields error badges ("not found") fail."""
    if not response.ok:
        return False, response.describe()
    ctype = response.content_type.split(";")[0].strip().lower()
    if not (ctype.startswith("image/") or ctype == "application/json"):
        return False, f"HTTP {response.status} but content type {ctype or 'missing'}"
    if ctype == "image/svg+xml":
        label = re.search(r'aria-label="([^"]*)"', response.text())
        if label and any(word in label.group(1).lower() for word in SHIELDS_ERROR_WORDS):
            return False, f"badge says '{label.group(1)}'"
    return True, ctype


def shields_fresh_url(url: str, nonce: str) -> str | None:
    """The same shields.io badge URL with a cache-busting query, or None for other hosts.

    shields.io caches a "package or version not found" badge for hours after a first publish;
    a URL it has not seen yet is resolved again from the registry.
    """
    parsed = urllib.parse.urlsplit(url)
    if parsed.hostname != "img.shields.io":
        return None
    extra = urllib.parse.urlencode({SHIELDS_FRESH_PARAM: nonce})
    query = f"{parsed.query}&{extra}" if parsed.query else extra
    return urllib.parse.urlunsplit(parsed._replace(query=query))


def _entry_matches(text: str) -> bool:
    return AUTHOR_NAME in text and AUTHOR_EMAIL in text


def author_package_json(text: str) -> tuple[bool, str]:
    data = json.loads(text)
    author = data.get("author")
    if isinstance(author, dict):
        value = f"{author.get('name', '')} <{author.get('email', '')}>"
    else:
        value = str(author or "")
    return _entry_matches(value), f"package.json author: {value or 'missing'}"


def _toml_array(text: str, name: str, section: str) -> str | None:
    """The raw ``name = [ ... ]`` array of a TOML section (no full TOML parser on Python 3.10)."""
    current = ""
    lines = text.splitlines()
    for index, line in enumerate(lines):
        stripped = line.strip()
        header = re.match(r"^\[([^\[\]]+)\]\s*(?:#.*)?$", stripped)
        if header:
            current = header.group(1).strip()
            continue
        if current != section or not re.match(rf"^{re.escape(name)}\s*=\s*\[", stripped):
            continue
        chunk = "\n".join(lines[index:])
        depth = 0
        for pos, char in enumerate(chunk):
            if char == "[":
                depth += 1
            elif char == "]":
                depth -= 1
                if depth == 0:
                    return chunk[chunk.index("[") + 1 : pos]
        return None
    return None


def author_cargo_toml(text: str) -> tuple[bool, str]:
    array = _toml_array(text, "authors", "package")
    if array is None:
        return False, "Cargo.toml [package] authors missing"
    entries = re.findall(r"\"([^\"]*)\"", array)
    return any(_entry_matches(e) for e in entries), "Cargo.toml authors: " + ", ".join(entries)


def author_pyproject(text: str) -> tuple[bool, str]:
    array = _toml_array(text, "authors", "project")
    if array is None:
        return False, "pyproject [project] authors missing"
    found = []
    ok = False
    for entry in re.findall(r"\{([^}]*)\}", array):
        name = re.search(r"name\s*=\s*\"([^\"]*)\"", entry)
        email = re.search(r"email\s*=\s*\"([^\"]*)\"", entry)
        value = f"{name.group(1) if name else ''} <{email.group(1) if email else ''}>"
        found.append(value)
        ok = ok or (
            name is not None
            and AUTHOR_NAME in name.group(1)
            and email is not None
            and email.group(1) == AUTHOR_EMAIL
        )
    return ok, "pyproject authors: " + (", ".join(found) or "empty")


def author_pom(text: str) -> tuple[bool, str]:
    root = ET.fromstring(text)
    for el in root.iter():
        if isinstance(el.tag, str) and "}" in el.tag:
            el.tag = el.tag.split("}", 1)[1]
    org = (root.findtext("organization/name") or "").strip()
    developers = []
    ok = False
    for dev in root.findall("developers/developer"):
        name = (dev.findtext("name") or "").strip()
        email = (dev.findtext("email") or "").strip()
        dev_org = (dev.findtext("organization") or "").strip()
        developers.append(f"{name} <{email}>")
        named = AUTHOR_NAME in name or AUTHOR_NAME in dev_org or AUTHOR_NAME in org
        ok = ok or (named and email == AUTHOR_EMAIL)
    detail = f"pom developers: {', '.join(developers) or 'missing'}; organization: {org or 'missing'}"
    return ok, detail


def author_go(files: dict[str, str]) -> tuple[bool, str]:
    """Go modules have no author field: a NOTICE or LICENSE (go/ first, then the root) names Grow Codes."""
    for path, text in files.items():
        if AUTHOR_NAME in text[:2000]:
            mail = " and opensource@grow.codes" if AUTHOR_EMAIL in text[:2000] else ""
            return True, f"n/a-go: Go modules carry no author field; {path} names Grow Codes{mail}"
    tried = ", ".join(files) or "no NOTICE/LICENSE found"
    return False, f"n/a-go: Go modules carry no author field; Grow Codes not named in {tried}"


AUTHOR_FILES = {
    "typescript": ("typescript/package.json", author_package_json),
    "rust": ("rust/Cargo.toml", author_cargo_toml),
    "python": ("python/pyproject.toml", author_pyproject),
    "java": ("java/pom.xml", author_pom),
}
GO_AUTHOR_FILES = ("go/NOTICE", "go/LICENSE", "NOTICE", "LICENSE")


def install_command(service: Service, lang: str, version: str, deep: bool) -> tuple[str, str]:
    """(image, ``sh -c`` script) that installs the published package in a fresh container."""
    image = INSTALL_IMAGES[lang]
    if lang == "typescript":
        pkg = service.npm
        script = (
            "set -eu; mkdir -p /work && cd /work && npm init -y >/dev/null"
            f" && npm install --no-audit --no-fund {pkg}@{version}"
            f" && node --input-type=module -e \"await import('{pkg}'); console.log('import ok')\""
        )
    elif lang == "rust":
        script = (
            "set -eu; cd /tmp && cargo new --quiet --vcs none x && cd x"
            f" && cargo add {service.crate}@={version} && cargo fetch"
        )
        if deep:
            script += " && cargo check"
    elif lang == "go":
        script = (
            "set -eu; mkdir -p /work && cd /work && go mod init x"
            f" && GOPROXY=https://proxy.golang.org go get {service.go_module}@v{version}"
        )
        if deep:
            script += (
                f" && printf 'package main\\n\\nimport _ \"{service.go_module}\"\\n\\nfunc main() {{}}\\n'"
                " > main.go && GOPROXY=https://proxy.golang.org go build ./..."
            )
    elif lang == "python":
        script = (
            "set -eu; pip install --no-cache-dir --disable-pip-version-check --root-user-action=ignore"
            f' "{service.pypi}=={version}" && python -c "import {service.py_import}; print(\'import ok\')"'
        )
        if deep:
            script += " && pip check"
    else:
        script = f"set -eu; mvn -B -q dependency:get -Dartifact={service.maven}:{version} && echo resolved"
    return image, script


@dataclass
class Check:
    status: str  # pass | fail | skip
    detail: str

    def as_json(self) -> dict[str, str]:
        return {"status": self.status, "detail": self.detail}


def check(ok: bool, detail: str) -> Check:
    return Check("pass" if ok else "fail", detail)


@dataclass
class Row:
    key: str
    lang: str
    version: str | None
    checks: dict[str, Check] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return all(self.checks.get(cid, Check("fail", "")).status == "pass" for cid in CHECK_IDS)

    def as_json(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "lang": self.lang,
            "version": self.version,
            "checks": {cid: self.checks[cid].as_json() for cid in CHECK_IDS if cid in self.checks},
            "pass": self.passed,
        }


def summarize(rows: Sequence[Row]) -> dict[str, int]:
    return {"packages": len(rows), "passed": sum(1 for r in rows if r.passed)}


def exit_code(rows: Sequence[Row]) -> int:
    return 0 if rows and all(r.passed for r in rows) else 1


CELL = {"pass": "ok", "fail": "FAIL", "skip": "skip"}


def _one_line(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def render_markdown(rows: Sequence[Row], meta: dict[str, str]) -> str:
    summary = summarize(rows)
    out = ["# SDK matrix check", ""]
    out.append(
        f"Generated {meta.get('generatedAt', '')} · sdk-kit `{meta.get('sdkKitCommit', 'unknown')[:12]}`"
        f" · version `{meta.get('version', 'auto')}`"
    )
    out.append("")
    out.append("| key | lang | version | " + " | ".join(CHECK_IDS) + " | pass |")
    out.append("| - | - | - | " + " | ".join("-" for _ in CHECK_IDS) + " | - |")
    for row in rows:
        cells = [CELL.get(row.checks[c].status, "?") if c in row.checks else "?" for c in CHECK_IDS]
        version = row.version or "?"
        out.append(
            f"| {row.key} | {row.lang} | {version} | "
            + " | ".join(cells)
            + f" | {'yes' if row.passed else 'no'} |"
        )
    out.append("")
    out.append(f"**{summary['passed']}/{summary['packages']} packages pass every check**")
    out.append("")
    out.append("## Failures")
    out.append("")
    failures = [
        f"- `{row.key}` {row.lang} {row.version or '?'} · `{cid}`: {_one_line(row.checks[cid].detail)}"
        for row in rows
        for cid in CHECK_IDS
        if cid in row.checks and row.checks[cid].status == "fail"
    ]
    out += failures or ["None."]
    skipped = sorted({cid for row in rows for cid, c in row.checks.items() if c.status == "skip"})
    if skipped:
        out += ["", f"Skipped (counts as not passing): {', '.join(f'`{c}`' for c in skipped)}."]
    return "\n".join(out) + "\n"


def build_report(rows: Sequence[Row], generated_at: str, commit: str) -> dict[str, Any]:
    return {
        "generatedAt": generated_at,
        "sdkKitCommit": commit,
        "rows": [r.as_json() for r in rows],
        "summary": summarize(rows),
    }


def b64_content(response: Response) -> str | None:
    """Text of a GitHub ``contents`` API file answer (``None`` when it is not a file)."""
    if not response.ok:
        return None
    data = response.json()
    if not isinstance(data, dict) or data.get("type") != "file":
        return None
    return base64.b64decode(str(data.get("content", ""))).decode("utf-8", errors="replace")


def utc_stamp(now: dt.datetime) -> str:
    return now.strftime("%Y%m%dT%H%M%SZ")


# --------------------------------------------------------------------------------------------------
# The checker
# --------------------------------------------------------------------------------------------------


class Memo:
    """Thread-safe compute-once cache for one run (nothing is kept between runs)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._futures: dict[tuple[str, ...], Future[Any]] = {}

    def get(self, key: tuple[str, ...], compute: Callable[[], T]) -> T:
        with self._lock:
            future = self._futures.get(key)
            owner = future is None
            if future is None:
                future = Future()
                self._futures[key] = future
        if owner:
            try:
                future.set_result(compute())
            except BaseException as exc:
                future.set_exception(exc)
        result: T = future.result()
        return result


@dataclass(frozen=True)
class CiInfo:
    run: dict[str, Any] | None
    jobs: list[dict[str, Any]]
    error: str = ""


class Checker:
    def __init__(
        self,
        services: dict[str, Service],
        template_readme: str,
        *,
        net: Net | None = None,
        docker: Docker | None = None,
        lock_dir: Path | None = DEFAULT_LOCK_DIR,
        deep: bool = False,
        log_dir: Path | None = None,
        progress: Callable[[str], None] | None = None,
        fresh_nonce: str | None = None,
    ) -> None:
        self.services = services
        self.template_readme = template_readme
        self.net = net or Net()
        self.docker = docker or Docker()
        self.lock_dir = lock_dir
        self.deep = deep
        self.log_dir = log_dir
        self.progress = progress or (lambda _msg: None)
        self.memo = Memo()
        #: Value of the shields.io cache-busting query (one per run, so retries are memoized too).
        self.fresh_nonce = fresh_nonce or dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    # ---- cached fetches ----------------------------------------------------------------------

    def gh(self, path: str) -> Response:
        return self.memo.get(("gh", path), lambda: self.net.gh_api(path))

    def http(self, url: str) -> Response:
        return self.memo.get(("http", url), lambda: self.net.http_get(url))

    def repo_file(self, key: str, path: str) -> str | None:
        return b64_content(self.gh(f"repos/{ORG}/{key}/contents/{path}?ref=main"))

    def repo_dir(self, key: str, path: str) -> list[dict[str, Any]] | None:
        response = self.gh(f"repos/{ORG}/{key}/contents/{path}?ref=main".replace("contents/?", "contents?"))
        if not response.ok:
            return None
        data = response.json()
        return data if isinstance(data, list) else None

    def manifest_version(self, key: str, lang: str) -> tuple[str | None, str]:
        text = self.repo_file(key, ".release-please-manifest.json")
        if text is None:
            return None, "no .release-please-manifest.json on main"
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return None, ".release-please-manifest.json is not JSON"
        version = data.get(lang)
        if not isinstance(version, str) or not VERSION_RE.match(version):
            return None, f".release-please-manifest.json has no version for '{lang}'"
        return version, "manifest"

    def ci(self, key: str) -> CiInfo:
        def compute() -> CiInfo:
            path = f"repos/{ORG}/{key}/actions/workflows/ci.yml/runs?branch=main&status=completed&per_page=1"
            response = self.net.gh_api(path)
            if not response.ok:
                return CiInfo(None, [], f"ci.yml runs: {response.describe()}")
            runs = response.json().get("workflow_runs") or []
            if not runs:
                return CiInfo(None, [], "no completed ci.yml run on main")
            run = runs[0]
            jobs: list[dict[str, Any]] = []
            page = 1
            while True:
                answer = self.net.gh_api(
                    f"repos/{ORG}/{key}/actions/runs/{run['id']}/jobs?per_page=100&page={page}"
                )
                if not answer.ok:
                    return CiInfo(run, jobs, f"jobs of run {run['id']}: {answer.describe()}")
                batch = answer.json().get("jobs") or []
                jobs += batch
                if len(batch) < 100:
                    break
                page += 1
            return CiInfo(run, jobs)

        return self.memo.get(("ci", key), compute)

    def artifact_summary(self, key: str, lang: str, run_id: int) -> tuple[dict[str, float] | None, str]:
        def compute() -> tuple[dict[str, float] | None, str]:
            listing = self.net.gh_api(f"repos/{ORG}/{key}/actions/runs/{run_id}/artifacts?per_page=100")
            if not listing.ok:
                return None, f"artifacts: {listing.describe()}"
            for art in listing.json().get("artifacts") or []:
                if art.get("name") != f"coverage-{lang}":
                    continue
                if art.get("expired"):
                    return None, f"artifact coverage-{lang} of run {run_id} expired"
                blob = self.net.gh_bytes(f"repos/{ORG}/{key}/actions/artifacts/{art['id']}/zip")
                if not blob.ok:
                    return None, f"artifact download: {blob.describe()}"
                try:
                    with zipfile.ZipFile(io.BytesIO(blob.body)) as archive:
                        return parse_coverage_summary(archive.read("summary.json").decode("utf-8")), ""
                except (zipfile.BadZipFile, KeyError, ValueError) as exc:
                    return None, f"artifact coverage-{lang}: unreadable summary.json ({exc})"
            return None, f"no coverage-{lang} artifact on run {run_id}"

        return self.memo.get(("artifact", key, lang, str(run_id)), compute)

    # ---- checks ------------------------------------------------------------------------------

    def check_ci_main(self, key: str, lang: str) -> Check:
        info = self.ci(key)
        if info.run is None:
            return Check("fail", info.error)
        run = info.run
        head = f"run {run.get('id')} ({str(run.get('head_sha', ''))[:7]}) {run.get('conclusion')}"
        if info.error:
            return Check("fail", f"{head}; {info.error}")
        lang_jobs = [j for j in info.jobs if str(j.get("name", "")).startswith(f"{lang} /")]
        if not lang_jobs:
            return Check("fail", f"{head}; no '{lang} /' jobs")
        bad = [f"{j['name']}={j.get('conclusion')}" for j in lang_jobs if j.get("conclusion") != "success"]
        ok = run.get("conclusion") == "success" and not bad
        detail = f"{head}; {len(lang_jobs)} {lang} job(s) " + (
            "success" if not bad else "not success: " + ", ".join(bad)
        )
        return check(ok, detail)

    def check_docker(self, key: str, lang: str) -> Check:
        info = self.ci(key)
        if info.run is None:
            return Check("fail", info.error)
        name = f"docker ({lang}) / docker ({lang})"
        job = next((j for j in info.jobs if j.get("name") == name), None)
        if job is None:
            return Check(
                "fail",
                f"run {info.run.get('id')}: no job '{name}'" + (f"; {info.error}" if info.error else ""),
            )
        return check(
            job.get("conclusion") == "success", f"run {info.run.get('id')}: {name} = {job.get('conclusion')}"
        )

    def check_coverage(self, key: str, lang: str) -> Check:
        metrics: dict[str, tuple[float, str]] = {}
        notes = []
        badge = self.http(f"https://{ORG}.github.io/{key}/badges/coverage-{lang}.json")
        if badge.ok:
            try:
                message = str(badge.json().get("message", ""))
                for metric, pct in parse_coverage_message(message).items():
                    metrics[metric] = (pct, "badge")
            except (ValueError, AttributeError):
                notes.append("badge is not JSON")
        else:
            notes.append(f"badge {badge.describe()}")
        if any(m not in metrics for m in REQUIRED_METRICS[lang]):
            info = self.ci(key)
            if info.run is None:
                notes.append(f"artifact fallback: {info.error}")
            else:
                summary, error = self.artifact_summary(key, lang, int(info.run["id"]))
                if summary is None:
                    notes.append(f"artifact fallback: {error}")
                else:
                    for metric, pct in summary.items():
                        metrics.setdefault(metric, (pct, f"artifact run {info.run['id']}"))
        status, detail = evaluate_coverage(lang, metrics)
        if notes and status == "fail":
            detail += "; " + "; ".join(notes)
        return Check(status, detail)

    def check_release(self, key: str, lang: str, version: str) -> Check:
        tag = release_tag(lang, version)
        response = self.gh(f"repos/{ORG}/{key}/releases/tags/{tag}")
        if not response.ok:
            return Check("fail", f"no GitHub release for tag {tag} ({response.describe()})")
        data = response.json()
        if data.get("draft"):
            return Check("fail", f"release {tag} is a draft")
        return Check(
            "pass", f"{tag}: '{data.get('name') or tag}' published {data.get('published_at') or '?'}"
        )

    def check_registry(self, key: str, lang: str, version: str) -> Check:
        service = self.services[key]
        url = registry_url(service, lang)
        response = self.http(url)
        registry = REGISTRY_NAME[lang]
        if not response.ok:
            return Check("fail", f"not on {registry} ({response.describe()}: {url})")
        try:
            versions = sort_versions(VERSION_PARSERS[lang](response.text()))
        except (ValueError, KeyError, TypeError, ET.ParseError) as exc:
            return Check("fail", f"{registry} answer unreadable: {exc}")
        listed = ", ".join(versions) or "none"
        if version not in versions:
            return Check("fail", f"{version} not listed on {registry} (listed: {listed})")
        return Check("pass", f"{version} on {registry} (listed: {listed})")

    def check_pages(self, key: str) -> Check:
        url = f"https://{ORG}.github.io/{key}/"
        response = self.http(url)
        return check(response.status == 200, f"{url} {response.describe()}")

    def check_badges(self, key: str, lang: str) -> Check:
        readme = self.repo_file(key, "README.md")
        if readme is None:
            return Check("fail", "README.md not readable on main")
        images = readme_images(readme)
        urls = images.get(None, []) + images.get(lang, [])
        if not urls:
            return Check("fail", "no badge images in README.md")
        bad = []
        stale = []
        for url in urls:
            if re.match(r"^https?://", url):
                ok, why = badge_ok(self.http(url))
                fresh = shields_fresh_url(url, self.fresh_nonce)
                if not ok and fresh is not None and why.startswith("badge says"):
                    # A first publish leaves shields.io serving its cached "not found" badge for
                    # hours; ask once more past the cache and report the stale copy as a note.
                    fresh_ok, fresh_why = badge_ok(self.http(fresh))
                    if fresh_ok:
                        ok = True
                        stale.append(f"{url} ({why} in the shields.io cache; uncached fetch ok)")
                    else:
                        why = f"{why}; uncached fetch: {fresh_why}"
            else:
                path = url.split("#", 1)[0].split("?", 1)[0].lstrip("./")
                ok = self.repo_file(key, path) is not None
                why = "missing in repo"
            if not ok:
                bad.append(f"{url} ({why})")
        if bad:
            return Check("fail", f"{len(bad)}/{len(urls)} badge(s) broken: " + "; ".join(bad))
        note = f"; stale: {'; '.join(stale)}" if stale else ""
        return Check(
            "pass",
            f"{len(urls)} badge(s) ok ({len(images.get(None, []))} common"
            f" + {len(images.get(lang, []))} {lang}){note}",
        )

    def check_readme(self, key: str) -> Check:
        readme = self.repo_file(key, "README.md")
        if readme is None:
            return Check("fail", "README.md not readable on main")
        missing = missing_sections(readme, self.template_readme)
        total = len(readme_headings(self.template_readme))
        if missing:
            return Check("fail", "missing sections: " + ", ".join(missing))
        return Check("pass", f"all {total} template sections present")

    def check_repo_files(self, key: str) -> Check:
        root = self.repo_dir(key, "")
        if root is None:
            return Check("fail", "repository root not readable")
        names = {str(e.get("name")) for e in root}
        missing = [n for n in ("LICENSE", "NOTICE", "AGENTS.md") if n not in names]
        skills = self.repo_dir(key, "skills") or []
        skill_dirs = [str(e.get("name")) for e in skills if e.get("type") == "dir"]
        with_skill = []
        for name in skill_dirs:
            entries = self.repo_dir(key, f"skills/{name}") or []
            if any(e.get("name") == "SKILL.md" and e.get("type") == "file" for e in entries):
                with_skill.append(name)
            else:
                missing.append(f"skills/{name}/SKILL.md")
        if not skill_dirs:
            missing.append("skills/*/SKILL.md")
        if missing:
            return Check("fail", "missing: " + ", ".join(missing))
        return Check(
            "pass", "LICENSE, NOTICE, AGENTS.md, " + ", ".join(f"skills/{n}/SKILL.md" for n in with_skill)
        )

    def check_author(self, key: str, lang: str) -> Check:
        if lang == "go":
            files = {}
            for path in GO_AUTHOR_FILES:
                text = self.repo_file(key, path)
                if text is not None:
                    files[path] = text
            return check(*author_go(files))
        path, parser = AUTHOR_FILES[lang]
        text = self.repo_file(key, path)
        if text is None:
            return Check("fail", f"{path} not readable on main")
        try:
            return check(*parser(text))
        except (ValueError, ET.ParseError) as exc:
            return Check("fail", f"{path} unreadable: {exc}")

    def check_install(self, key: str, lang: str, version: str) -> Check:
        image, script = install_command(self.services[key], lang, version, self.deep)
        name = f"matrix-check-{key}-{lang}-{secrets.token_hex(4)}"
        env = {"CARGO_BUILD_JOBS": "4", "GOFLAGS": "-p=4", "NPM_CONFIG_UPDATE_NOTIFIER": "false"}
        timeout = DEEP_INSTALL_TIMEOUT if self.deep else INSTALL_TIMEOUT
        started = time.monotonic()
        with docker_lock(self.lock_dir) as lock:
            self.progress(f"install {key} {lang} {version} in {image} ({lock})")
            result = self.docker.run(image, script, name, env, timeout)
            attempts = 1
            # 125 = the Docker daemon failed (often an image pull); retry with backoff.
            while result.returncode == 125 and attempts < HTTP_ATTEMPTS:
                time.sleep(5 * attempts)
                result = self.docker.run(image, script, name, env, timeout)
                attempts += 1
        seconds = time.monotonic() - started
        log_note = ""
        if self.log_dir is not None:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            log = self.log_dir / f"install-{key}-{lang}.log"
            log.write_text(f"$ docker run --rm {image} sh -c '{script}'\n{result.output}", encoding="utf-8")
            log_note = f"; log logs/{log.name}"
        if result.returncode == 0:
            return Check("pass", f"{image}: installed {version} in {seconds:.0f} s{log_note}")
        tail = " / ".join(line for line in result.output.strip().splitlines()[-3:] if line.strip())
        return Check(
            "fail", f"{image}: exit {result.returncode} after {seconds:.0f} s: {tail[-400:]}{log_note}"
        )

    # ---- rows --------------------------------------------------------------------------------

    def resolve_version(self, key: str, lang: str, requested: str) -> tuple[str | None, str]:
        if requested != "auto":
            return requested, "given"
        return self.manifest_version(key, lang)

    def network_checks(self, row: Row, version_error: str) -> None:
        key, lang, version = row.key, row.lang, row.version
        checks = row.checks
        checks["ci_main"] = self.check_ci_main(key, lang)
        checks["coverage"] = self.check_coverage(key, lang)
        checks["docker_integration"] = self.check_docker(key, lang)
        if version is None:
            for cid in ("github_release", "registry"):
                checks[cid] = Check("fail", f"version unknown: {version_error}")
        else:
            checks["github_release"] = self.check_release(key, lang, version)
            checks["registry"] = self.check_registry(key, lang, version)
        checks["pages"] = self.check_pages(key)
        checks["badges"] = self.check_badges(key, lang)
        checks["readme_sections"] = self.check_readme(key)
        checks["repo_files"] = self.check_repo_files(key)
        checks["author"] = self.check_author(key, lang)

    def run(
        self,
        keys: Sequence[str],
        langs: Sequence[str],
        *,
        version: str,
        jobs: int,
        install_jobs: int,
        skip_install: bool,
    ) -> list[Row]:
        rows = [Row(key, lang, None) for key in keys for lang in langs]
        errors: dict[tuple[str, str], str] = {}

        def network(row: Row) -> None:
            ver, why = self.resolve_version(row.key, row.lang, version)
            row.version = ver
            if ver is None:
                errors[(row.key, row.lang)] = why
            try:
                self.network_checks(row, why)
            except Exception as exc:  # one broken row must not stop the matrix
                for cid in CHECK_IDS:
                    if cid != "install":
                        row.checks.setdefault(
                            cid, Check("fail", f"internal error: {type(exc).__name__}: {exc}")
                        )
            self.progress(f"checked {row.key} {row.lang} {row.version or '?'}")

        with ThreadPoolExecutor(max_workers=jobs) as pool:
            list(pool.map(network, rows))

        def install(row: Row) -> None:
            if row.version is None:
                row.checks["install"] = Check(
                    "fail", f"version unknown: {errors.get((row.key, row.lang), '')}"
                )
                return
            try:
                row.checks["install"] = self.check_install(row.key, row.lang, row.version)
            except Exception as exc:
                row.checks["install"] = Check("fail", f"internal error: {type(exc).__name__}: {exc}")

        if skip_install:
            for row in rows:
                row.checks["install"] = Check("skip", "--skip-install")
        else:
            with ThreadPoolExecutor(max_workers=install_jobs) as pool:
                list(pool.map(install, rows))
        return rows


# --------------------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------------------


def sdk_kit_commit(root: Path = REPO_ROOT) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    return proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() else "unknown"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="matrix-check",
        description="Verify every published SDK package (key x language); see docs/matrix-check.md.",
    )
    parser.add_argument(
        "--keys",
        default="",
        help="service keys, space or comma separated (default: all in spec/services.json)",
    )
    parser.add_argument("--langs", default=" ".join(LANGS), help='languages (default: "%(default)s")')
    parser.add_argument(
        "--out", default="", help="output directory (default: build/matrix-check/<UTC stamp>/)"
    )
    parser.add_argument(
        "--version",
        default="auto",
        help="version to check, or 'auto' = per language the version in the manifest on main",
    )
    parser.add_argument(
        "--skip-install", action="store_true", help="do not run fresh-container installs (install = skip)"
    )
    parser.add_argument(
        "--deep", action="store_true", help="installs also compile (cargo check, go build, pip check)"
    )
    parser.add_argument("--jobs", type=int, default=8, help="parallel network checks (default: 8)")
    parser.add_argument(
        "--install-jobs", type=int, default=2, help="parallel Docker installs, 1..4 (default: 2)"
    )
    parser.add_argument(
        "--services", default=str(REPO_ROOT / "spec" / "services.json"), help=argparse.SUPPRESS
    )
    parser.add_argument("--lock-dir", default=str(DEFAULT_LOCK_DIR), help=argparse.SUPPRESS)
    parser.add_argument("--quiet", action="store_true", help="no progress lines on stderr")
    return parser


@dataclass(frozen=True)
class Options:
    keys: list[str]
    langs: list[str]
    out: Path
    version: str
    skip_install: bool
    deep: bool
    jobs: int
    install_jobs: int
    lock_dir: Path
    quiet: bool


def parse_options(argv: Sequence[str], services: dict[str, Service], now: dt.datetime) -> Options:
    """Validate the command line; raises ``UsageError`` (exit 2)."""
    args = build_parser().parse_args(list(argv))
    keys = split_list(args.keys) or list(services)
    unknown = [k for k in keys if k not in services]
    if unknown:
        raise UsageError(f"unknown key(s): {', '.join(unknown)} (known: {', '.join(services)})")
    langs = split_list(args.langs)
    bad_langs = [lang for lang in langs if lang not in LANGS]
    if not langs or bad_langs:
        raise UsageError(
            f"unknown language(s): {', '.join(bad_langs) or '(none given)'} (known: {' '.join(LANGS)})"
        )
    langs = [lang for lang in LANGS if lang in langs]
    version = args.version.strip()
    if version != "auto" and not VERSION_RE.match(version):
        raise UsageError(f"--version must be 'auto' or a version like 1.0.0, not '{version}'")
    if args.jobs < 1 or args.jobs > 64:
        raise UsageError("--jobs must be between 1 and 64")
    if args.install_jobs < 1 or args.install_jobs > 4:
        raise UsageError("--install-jobs must be between 1 and 4")
    out = Path(args.out) if args.out else REPO_ROOT / "build" / "matrix-check" / utc_stamp(now)
    return Options(
        keys=keys,
        langs=langs,
        out=out,
        version=version,
        skip_install=args.skip_install,
        deep=args.deep,
        jobs=args.jobs,
        install_jobs=args.install_jobs,
        lock_dir=Path(args.lock_dir),
        quiet=args.quiet,
    )


def services_path(argv: Sequence[str]) -> Path:
    known, _ = build_parser().parse_known_args(list(argv))
    return Path(known.services)


def main(
    argv: Sequence[str] | None = None,
    net: Net | None = None,
    docker: Docker | None = None,
    now: dt.datetime | None = None,
    commit: str | None = None,
) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    now = now or dt.datetime.now(dt.timezone.utc)
    try:
        services = load_services(services_path(argv))
        options = parse_options(argv, services, now)
    except UsageError as exc:
        print(f"matrix-check: error: {exc}", file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError) as exc:
        print(f"matrix-check: error: cannot read services: {exc}", file=sys.stderr)
        return 2
    template = (REPO_ROOT / "template" / "common" / "README.md").read_text(encoding="utf-8")
    lock = threading.Lock()

    def progress(message: str) -> None:
        if not options.quiet:
            with lock:
                print(f"==> {message}", file=sys.stderr, flush=True)

    options.out.mkdir(parents=True, exist_ok=True)
    checker = Checker(
        services,
        template,
        net=net,
        docker=docker,
        lock_dir=options.lock_dir,
        deep=options.deep,
        log_dir=options.out / "logs",
        progress=progress,
        fresh_nonce=now.strftime("%Y%m%dT%H%M%SZ"),
    )
    progress(
        f"matrix-check: {len(options.keys)} key(s) x {len(options.langs)} lang(s),"
        f" version {options.version}, out {options.out}"
    )
    rows = checker.run(
        options.keys,
        options.langs,
        version=options.version,
        jobs=options.jobs,
        install_jobs=options.install_jobs,
        skip_install=options.skip_install,
    )
    generated_at = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    sha = commit if commit is not None else sdk_kit_commit()
    report = build_report(rows, generated_at, sha)
    markdown = render_markdown(
        rows, {"generatedAt": generated_at, "sdkKitCommit": sha, "version": options.version}
    )
    (options.out / "matrix.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    (options.out / "matrix.md").write_text(markdown, encoding="utf-8")
    sys.stdout.write(markdown)
    progress(f"wrote {options.out / 'matrix.json'} and {options.out / 'matrix.md'}")
    return exit_code(rows)


if __name__ == "__main__":
    os.environ.setdefault("PYTHONUNBUFFERED", "1")
    sys.exit(main())
