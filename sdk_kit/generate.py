"""``sdk-kit new`` and ``sdk-kit sync``: write a rendered repository to disk."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import re
import shutil
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from sdk_kit import __version__, keep
from sdk_kit.kit import Kit
from sdk_kit.render import RenderedFile, is_generated_bytes, render
from sdk_kit.services import (
    DEFAULT_PACKAGE_VERSION,
    DEMO,
    LANGS,
    Service,
    ServiceError,
    find_service,
    normalize_categories,
)

MANIFEST = ".sdk-kit.json"
RELEASE_MANIFEST = ".release-please-manifest.json"
RELEASE_CONFIG = "release-please-config.json"
JAVA_INTEGRATION_POM = "java/integration/pom.xml"
UNRELEASED = "0.0.0"
_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")


class GenerateError(RuntimeError):
    """The destination cannot be written (not empty, not an sdk-kit repo, ...)."""


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


_RELEASE_MARK = b"x-release-please-version"
_RELEASE_SEMVER_RE = re.compile(rb"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?")


def _release_neutral(data: bytes) -> bytes:
    """``data`` with the version on every ``x-release-please-version`` line replaced by ``0.0.0``.

    Release PRs bump those lines in generated files (``version.ts``, ``pom.xml``, ...); the
    recorded hash ignores them so a release never makes a generated file look locally modified.
    """
    if _RELEASE_MARK not in data:
        return data
    lines = data.split(b"\n")
    for index, line in enumerate(lines):
        if _RELEASE_MARK in line:
            lines[index] = _RELEASE_SEMVER_RE.sub(b"0.0.0", line, count=1)
    return b"\n".join(lines)


def content_sha256(data: bytes) -> str:
    """SHA-256 recorded for a file: keep-region bodies removed and release-please versions neutral."""
    return sha256(_release_neutral(keep.strip_bytes(data)))


def recorded_matches(recorded: Mapping[str, Any], data: bytes) -> bool:
    """Whether ``data`` is the content sdk-kit recorded (also accepts hashes of sdk-kit < 0.5)."""
    expected = recorded.get("sha256")
    stripped = keep.strip_bytes(data)
    return expected in (sha256(_release_neutral(stripped)), sha256(stripped))


def _record(item: RenderedFile) -> dict[str, Any]:
    if item.link is not None:
        return {"path": item.path, "symlink": item.link}
    return {"path": item.path, "sha256": content_sha256(item.data), "generated": item.generated}


def _non_empty_regions(data: bytes) -> tuple[str, ...]:
    """Names of the keep regions of ``data`` that hold service content."""
    if b"@sdk-kit:" not in data:
        return ()
    try:
        found = keep.bodies(data.decode("utf-8"))
    except (UnicodeDecodeError, keep.KeepError):
        return ()
    return tuple(name for name, body in found.items() if body.strip())


def _with_kept_regions(item: RenderedFile, data: bytes) -> tuple[RenderedFile, tuple[str, ...]]:
    """``item`` with the keep-region bodies of the existing file ``data``, plus dropped regions."""
    if b"@sdk-kit:" not in data and b"@sdk-kit:" not in item.data:
        return item, ()
    rendered, existing = item.data.decode("utf-8"), data.decode("utf-8")
    merged = keep.merge(rendered, existing, item.path)
    return replace(item, data=merged.text.encode("utf-8")), merged.dropped


def _write(dest: Path, item: RenderedFile) -> None:
    target = dest / item.path
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_symlink() or target.is_file():
        target.unlink()
    elif target.is_dir():
        shutil.rmtree(target)
    if item.link is not None:
        target.symlink_to(item.link)
        return
    target.write_bytes(item.data)
    target.chmod(item.mode)


def _is_empty_dir(path: Path) -> bool:
    return not any(child.name != ".git" for child in path.iterdir())


@dataclass
class Manifest:
    """Content of ``.sdk-kit.json`` in a generated repository."""

    key: str
    categories: list[str]
    sdk_kit_version: str = __version__
    package_version: str = DEFAULT_PACKAGE_VERSION
    service: dict[str, Any] = field(default_factory=dict)
    files: dict[str, dict[str, Any]] = field(default_factory=dict)

    def to_json(self) -> str:
        data = {
            "sdkKitVersion": self.sdk_kit_version,
            "key": self.key,
            "categories": self.categories,
            "packageVersion": self.package_version,
            "service": self.service,
            "generatedFiles": [self.files[path] for path in sorted(self.files)],
        }
        return json.dumps(data, indent=2, ensure_ascii=False) + "\n"

    @classmethod
    def load(cls, dest: Path) -> Manifest:
        path = dest / MANIFEST
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise GenerateError(f"{dest} has no {MANIFEST}; generate it with 'sdk-kit new' first") from exc
        except json.JSONDecodeError as exc:
            raise GenerateError(f"{path} is not valid JSON: {exc}") from exc
        if not isinstance(data, dict) or not isinstance(data.get("key"), str):
            raise GenerateError(f"{path} is not an sdk-kit manifest")
        entries = data.get("generatedFiles", [])
        files = {e["path"]: e for e in entries if isinstance(e, dict) and isinstance(e.get("path"), str)}
        return cls(
            key=data["key"],
            categories=list(data.get("categories", [])),
            sdk_kit_version=str(data.get("sdkKitVersion", "")),
            package_version=str(data.get("packageVersion", DEFAULT_PACKAGE_VERSION)),
            service=dict(data.get("service", {})),
            files=files,
        )

    def save(self, dest: Path) -> None:
        (dest / MANIFEST).write_text(self.to_json(), encoding="utf-8")


def new(
    kit: Kit,
    service: Service,
    dest: Path,
    *,
    force: bool = False,
    package_version: str = DEFAULT_PACKAGE_VERSION,
) -> list[str]:
    """Generate a new repository for ``service`` at ``dest``. Returns the written paths."""
    if dest.exists() and not dest.is_dir():
        raise GenerateError(f"{dest} exists and is not a directory")
    if dest.is_dir() and not _is_empty_dir(dest) and not force:
        raise GenerateError(f"{dest} is not empty; pass --force to overwrite")
    files = render(kit, service, package_version)
    dest.mkdir(parents=True, exist_ok=True)
    for item in files.values():
        _write(dest, item)
    Manifest(
        key=service.key,
        categories=list(service.categories),
        package_version=package_version,
        service=service.to_dict(),
        files={path: _record(item) for path, item in files.items()},
    ).save(dest)
    return list(files)


@dataclass
class SyncReport:
    """What ``sdk-kit sync`` did (or would do with ``dry_run``)."""

    updated: list[str] = field(default_factory=list)
    created: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    modified: list[str] = field(default_factory=list)  # locally modified generated files, kept
    owned: list[str] = field(default_factory=list)  # header removed locally: now service-owned, kept
    # service-owned copies the template now generates, never edited since sdk-kit wrote them: replaced
    adopted: list[str] = field(default_factory=list)
    # generated files whose existing keep region the template no longer has (region name in brackets)
    dropped: list[str] = field(default_factory=list)
    # one-off edits of service-owned files (``<path> (<what changed>)``); never a conflict
    migrated: list[str] = field(default_factory=list)
    # ``--adopt``/``--overwrite`` patterns that match no file the template renders (``--adopt 'x'``)
    unmatched: list[str] = field(default_factory=list)

    @property
    def conflicts(self) -> bool:
        return bool(self.modified or self.dropped)


def _current(dest: Path, path: str) -> tuple[bytes | None, str | None]:
    """(file bytes, symlink target) of ``dest/path``; both ``None`` when it does not exist."""
    target = dest / path
    if target.is_symlink():
        return None, str(target.readlink())
    if target.is_file():
        return target.read_bytes(), None
    return None, None


def _sync_service(kit: Kit, manifest: Manifest, override: Service | None) -> Service:
    if override is not None:
        return override
    if manifest.key == DEMO.key:
        return DEMO
    try:
        return find_service(manifest.key, kit.services)
    except ServiceError:
        if not manifest.service:
            raise
        return Service.from_dict(manifest.service)


def released_versions(dest: Path) -> dict[str, str]:
    """Package versions release-please has released, per language (``.release-please-manifest.json``).

    Release PRs bump the version in generated files too (``typescript/src/core/version.ts``,
    ``java/pom.xml``), so ``sync`` renders those languages with the released version instead of
    the original ``packageVersion``. ``0.0.0`` means "not released yet" and is ignored.
    """
    try:
        data = json.loads((dest / RELEASE_MANIFEST).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        lang: version
        for lang in LANGS
        if isinstance(version := data.get(lang), str) and _SEMVER_RE.match(version) and version != UNRELEASED
    }


@dataclass(frozen=True)
class RepoRender:
    """The template rendered for an existing repository (what ``sync`` compares against)."""

    manifest: Manifest
    service: Service
    files: dict[str, RenderedFile]


def render_repo(
    kit: Kit,
    dest: Path,
    *,
    service: Service | None = None,
    categories: tuple[str, ...] | None = None,
) -> RepoRender:
    """Render the template for the repository at ``dest`` (its manifest, categories and versions)."""
    manifest = Manifest.load(dest)
    svc = _sync_service(kit, manifest, service)
    if svc.key != manifest.key:
        raise GenerateError(f"{dest} was generated for {manifest.key!r}, not {svc.key!r}")
    chosen = categories or (tuple(manifest.categories) if manifest.categories else svc.categories)
    svc = svc.with_categories(normalize_categories(list(chosen)))
    files = render(kit, svc, manifest.package_version, released_versions(dest))
    return RepoRender(manifest, svc, files)


def matches(path: str, patterns: Sequence[str]) -> bool:
    """True when the repo-relative ``path`` matches one of the fnmatch ``patterns`` (``*`` crosses ``/``)."""
    return any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns)


# --- migrations: one-off edits of service-owned files that sync cannot re-render -------------------


def _skip_ws(text: str, index: int) -> int:
    while index < len(text) and text[index] in " \t\r\n":
        index += 1
    return index


def _json_value_end(text: str, index: int) -> int:
    """Index just after the JSON value that starts at ``index`` (string and bracket aware)."""
    if text[index] == '"':
        index += 1
        while text[index] != '"':
            index += 2 if text[index] == "\\" else 1
        return index + 1
    if text[index] in "{[":
        depth = 0
        while True:
            char = text[index]
            if char == '"':
                index = _json_value_end(text, index)
                continue
            if char in "{[":
                depth += 1
            elif char in "}]":
                depth -= 1
                if depth == 0:
                    return index + 1
            index += 1
    while index < len(text) and text[index] not in ",}] \t\r\n":
        index += 1
    return index


@dataclass(frozen=True)
class _Member:
    key: str
    start: int  # the opening quote of the key
    value_start: int
    value_end: int


def _json_members(text: str, open_brace: int) -> tuple[list[_Member], int]:
    """Members of the JSON object whose ``{`` is at ``open_brace``, and the index of its ``}``."""
    members: list[_Member] = []
    index = _skip_ws(text, open_brace + 1)
    while text[index] != "}":
        key_end = _json_value_end(text, index)
        key = json.loads(text[index:key_end])
        value_start = _skip_ws(text, _skip_ws(text, key_end) + 1)  # past the ':'
        value_end = _json_value_end(text, value_start)
        members.append(_Member(key, index, value_start, value_end))
        index = _skip_ws(text, value_end)
        if text[index] == ",":
            index = _skip_ws(text, index + 1)
    return members, index


def _line_indent(text: str, index: int) -> str:
    line_start = text.rfind("\n", 0, index) + 1
    line = text[line_start:index]
    return line[: len(line) - len(line.lstrip())]


def _append_to_json_array(text: str, start: int, end: int, value: str) -> str:
    """``text`` with ``value`` (JSON) appended to the array ``text[start:end]``, in its layout."""
    inner = text[start + 1 : end - 1]
    if not inner.strip():
        return f"{text[:start]}[{value}]{text[end:]}"
    last = start + 1 + len(inner.rstrip())  # just after the last element
    addition = f",\n{_line_indent(text, last)}{value}" if "\n" in inner else f", {value}"
    return text[:last] + addition + text[last:]


def add_java_extra_file(text: str, entry: str) -> str | None:
    """``release-please-config.json`` text with ``entry`` in ``packages.java.extra-files``.

    Returns ``None`` when nothing has to change (no Java package, entry present, not JSON). The edit
    is made in the text, so key order, compact arrays and indentation stay as they are; the result
    is checked against the parsed JSON and, if the layout is unusual, re-serialised (2 spaces).
    """
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    packages = data.get("packages") if isinstance(data, dict) else None
    java = packages.get("java") if isinstance(packages, dict) else None
    if not isinstance(java, dict):
        return None
    extra = java.get("extra-files", [])
    if not isinstance(extra, list) or entry in extra:
        return None
    java["extra-files"] = [*extra, entry]
    value = json.dumps(entry)
    edited: str | None = None
    try:
        root = _skip_ws(text, 0)
        top, _ = _json_members(text, root)
        pkgs = next(m for m in top if m.key == "packages")
        langs, _ = _json_members(text, pkgs.value_start)
        java_member = next(m for m in langs if m.key == "java")
        fields, close = _json_members(text, java_member.value_start)
        current = next((m for m in fields if m.key == "extra-files"), None)
        if current is not None:
            edited = _append_to_json_array(text, current.value_start, current.value_end, value)
        elif fields:
            last = fields[-1].value_end
            sep = f",\n{_line_indent(text, fields[-1].start)}" if "\n" in text[last:close] else ", "
            edited = f'{text[:last]}{sep}"extra-files": [{value}]{text[last:]}'
    except (StopIteration, IndexError, json.JSONDecodeError):  # pragma: no cover - parsed above
        edited = None
    try:
        if edited is not None and json.loads(edited) == data:
            return edited
    except json.JSONDecodeError:  # pragma: no cover - defensive: the edit keeps the text valid
        pass
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def _migrate_release_config(dest: Path, files: Mapping[str, RenderedFile]) -> tuple[str, str, str] | None:
    """Release PRs must bump ``java/integration/pom.xml`` too (``<sdk.version>`` marker)."""
    if not ((dest / JAVA_INTEGRATION_POM).is_file() or JAVA_INTEGRATION_POM in files):
        return None
    config = dest / RELEASE_CONFIG
    if config.is_symlink() or not config.is_file():
        return None
    entry = JAVA_INTEGRATION_POM.removeprefix("java/")
    edited = add_java_extra_file(config.read_text(encoding="utf-8"), entry)
    if edited is None:
        return None
    return RELEASE_CONFIG, edited, f"java extra-files += {entry}"


# name -> function(dest, rendered files) -> (path, new text, description) or None when nothing to do
MIGRATIONS: dict[str, Callable[[Path, Mapping[str, RenderedFile]], tuple[str, str, str] | None]] = {
    "release_config": _migrate_release_config,
}


def sync(
    kit: Kit,
    dest: Path,
    *,
    force: bool = False,
    dry_run: bool = False,
    service: Service | None = None,
    categories: tuple[str, ...] | None = None,
    adopt: Sequence[str] = (),
    overwrite: Sequence[str] = (),
) -> SyncReport:
    """Re-render the template and refresh sdk-kit-owned files of an existing repository.

    ``adopt``: fnmatch patterns (repo-relative paths) of service-owned copies of files the template
    now generates that are replaced by the generated version even when edited (keep-region bodies
    come from the copy when it has markers). ``overwrite``: patterns of locally modified generated
    files to overwrite (``force`` for those paths only; keep regions are still kept).
    """
    rendered_repo = render_repo(kit, dest, service=service, categories=categories)
    manifest, svc, files = rendered_repo.manifest, rendered_repo.service, rendered_repo.files
    report = SyncReport()
    for flag, patterns in (("--adopt", adopt), ("--overwrite", overwrite)):
        report.unmatched += [f"{flag} {p!r}" for p in patterns if not any(matches(f, [p]) for f in files)]
    records = dict(manifest.files)

    def write(item: RenderedFile, bucket: list[str]) -> None:
        bucket.append(item.path)
        records[item.path] = _record(item)
        if not dry_run:
            _write(dest, item)

    for path, rendered in files.items():
        item = rendered
        data, link = _current(dest, path)
        exists = data is not None or link is not None
        recorded = manifest.files.get(path)
        managed = item.generated or item.is_link or path.startswith("conformance/")
        if not exists:
            if managed or recorded is None:
                write(item, report.created)
            continue
        if (item.is_link and link == item.link) or (not item.is_link and data == item.data):
            report.unchanged.append(path)
            records[path] = _record(item)
            continue
        if not managed:
            continue  # service-owned file: never touched
        if item.generated and (data is None or not is_generated_bytes(data)):
            # A file the template used to write once (no header) and now generates: take it over
            # when the repository never changed it (same hash as recorded), otherwise it stays theirs.
            untouched = (
                data is not None
                and recorded is not None
                and not recorded.get("generated")
                and recorded_matches(recorded, data)
            )
            if untouched:
                write(item, report.adopted)
            elif matches(path, adopt):
                lost: tuple[str, ...] = ()
                if data is not None:
                    item, lost = _with_kept_regions(item, data)
                if lost and not force:
                    report.dropped.append(f"{path} [{', '.join(lost)}]")
                else:
                    write(item, report.adopted)
            else:
                report.owned.append(path)
            continue
        dropped: tuple[str, ...] = ()
        if item.generated and data is not None:
            item, dropped = _with_kept_regions(item, data)
            if data == item.data:
                report.unchanged.append(path)
                records[path] = _record(item)
                continue
        pristine = recorded is not None and (
            (link is not None and recorded.get("symlink") == link)
            or (data is not None and recorded_matches(recorded, data))
        )
        if not pristine and not (force or matches(path, overwrite)):
            report.modified.append(path)
            continue
        if dropped and not force:
            report.dropped.append(f"{path} [{', '.join(dropped)}]")
            continue
        write(item, report.updated)

    for path, recorded in manifest.files.items():
        if path in files:
            continue
        stale_managed = recorded.get("generated") or "symlink" in recorded or path.startswith("conformance/")
        if not stale_managed:
            continue
        data, link = _current(dest, path)
        if data is None and link is None:
            records.pop(path, None)
            continue
        pristine = (link is not None and recorded.get("symlink") == link) or (
            data is not None and recorded_matches(recorded, data)
        )
        if not pristine and not force:
            report.modified.append(path)
            continue
        lost = _non_empty_regions(data) if data is not None else ()
        if lost and not force:
            report.dropped.append(f"{path} [{', '.join(lost)}]")
            continue
        report.removed.append(path)
        records.pop(path, None)
        if not dry_run:
            (dest / path).unlink()

    for migrate in MIGRATIONS.values():
        change = migrate(dest, files)
        if change is None:
            continue
        rel, text, what = change
        report.migrated.append(f"{rel} ({what})")
        if not dry_run:
            (dest / rel).write_text(text, encoding="utf-8")

    if not dry_run:
        manifest.sdk_kit_version = __version__
        manifest.categories = list(svc.categories)
        manifest.service = svc.to_dict()
        manifest.files = records
        manifest.save(dest)
    return report
