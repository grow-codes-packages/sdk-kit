"""``sdk-kit deps``: align the service-owned dependency manifests with the template.

``typescript/package.json`` and ``rust/Cargo.toml`` are written once by ``sdk-kit new`` and then
belong to the service repository (it adds its own packages and crates), so ``sync`` never touches
them. ``deps`` brings the packages and crates the template defines up to the template's ranges for
the repository's categories, without touching anything else:

- ``typescript/package.json``: every name in the rendered ``dependencies``, ``devDependencies`` and
  ``peerDependencies`` gets the template's range (added when missing; a peer added this way also
  gets its ``peerDependenciesMeta`` entry). Other names are never touched; ``--prune`` removes only
  names of :data:`PRUNABLE_TS` that the template no longer has.
- ``rust/Cargo.toml`` (text-level, comments and layout kept): for crates in both files the
  ``version`` and ``features`` come from the template (service-only features are kept, except the
  retired ones in :data:`RETIRED_RUST_FEATURES`); missing template crates are added to the same
  table; ``[features]`` entries the template defines get the template's value (``default`` only
  gains the template's missing entries). Service crates are never removed.

A version the repository already has that is newer than the template's is kept (no downgrades).
Lockfiles are not touched: run ``npm install`` / ``cargo update -p <crate>`` afterwards.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sdk_kit.generate import GenerateError, render_repo
from sdk_kit.kit import Kit

PACKAGE_JSON = "typescript/package.json"
CARGO_TOML = "rust/Cargo.toml"
TS_SECTIONS = ("dependencies", "devDependencies", "peerDependencies")
TS_PEER_META = "peerDependenciesMeta"
# Packages an earlier template had and the current one dropped; ``--prune`` removes them.
PRUNABLE_TS: frozenset[str] = frozenset(
    {
        "@opentelemetry/sdk-trace-base",
        "@opentelemetry/sdk-trace-node",
        "license-checker-rseidelsohn",  # replaced by typescript/scripts/license-check.mjs
    }
)
# Crate features an earlier template used that no longer exist upstream; never kept as service extras.
RETIRED_RUST_FEATURES: dict[str, frozenset[str]] = {
    "reqwest": frozenset({"rustls-tls", "rustls-tls-native-roots", "rustls-tls-webpki-roots"}),
}
FEATURES_TABLE = "features"
DEP_TABLE_RE = re.compile(r"^(?:target\..+\.)?(?:dev-|build-)?dependencies$")

_VERSION_RE = re.compile(r"^[\s^~=<>v]*(\d+)(?:\.(\d+))?(?:\.(\d+))?")
_KEY_PART = r"(?:\"(?:[^\"\\\n]|\\.)*\"|'[^'\n]*'|[A-Za-z0-9_-]+)"
_KEY_RE = re.compile(rf"[ \t]*({_KEY_PART}(?:[ \t]*\.[ \t]*{_KEY_PART})*)[ \t]*=[ \t]*")
_KEY_PART_RE = re.compile(_KEY_PART)
_HEADER_RE = re.compile(r"^\[(\[)?\s*([^\[\]]+?)\s*\]\]?\s*(?:#.*)?$")


@dataclass
class DepsReport:
    """What ``sdk-kit deps`` changed (or would change with ``dry_run``)."""

    lines: list[str] = field(default_factory=list)  # ``deps: <file>: <change>``
    changed: list[str] = field(default_factory=list)  # files written (or to be written)


def version_key(spec: str) -> tuple[int, int, int] | None:
    """``(major, minor, patch)`` of the first version in a range (``^1.9.1``, ``0.31``, ``>=4``)."""
    match = _VERSION_RE.match(spec)
    if match is None:
        return None
    major, minor, patch = (int(part) if part else 0 for part in match.groups())
    return major, minor, patch


def is_newer(current: str, template: str) -> bool:
    """True when ``current`` starts at a higher version than ``template`` (both parseable)."""
    a, b = version_key(current), version_key(template)
    return a is not None and b is not None and a > b


# --- typescript/package.json ---------------------------------------------------------------------


def align_package_json(current: str, template: str, *, prune: bool = False) -> tuple[str, list[str]]:
    """``current`` with the template's dependency ranges, and the change lines."""
    data = json.loads(current)
    wanted_all = json.loads(template)
    if not isinstance(data, dict) or not isinstance(wanted_all, dict):
        raise ValueError("not a JSON object")
    changes: list[str] = []
    mutated = False
    for section in TS_SECTIONS:
        wanted = wanted_all.get(section)
        if not isinstance(wanted, dict) or not wanted:
            continue
        have = data.get(section)
        if have is None:
            have = data[section] = {}
        if not isinstance(have, dict):
            changes.append(f"{section} is not an object (skipped)")
            continue
        was_sorted = list(have) == sorted(have)
        added = False
        for name, spec in wanted.items():
            old = have.get(name)
            if old is None:
                have[name] = spec
                changes.append(f"{name} added {spec} ({section})")
                added = mutated = True
                if section == "peerDependencies":
                    _add_peer_meta(data, wanted_all, name)
            elif old != spec:
                if isinstance(old, str) and isinstance(spec, str) and is_newer(old, spec):
                    changes.append(f"{name} {old} kept (newer than the template's {spec}) ({section})")
                    continue
                have[name] = spec
                changes.append(f"{name} {old} -> {spec} ({section})")
                mutated = True
        for name in [n for n in have if n in PRUNABLE_TS and n not in wanted]:
            if not prune:
                changes.append(
                    f"{name} {have[name]} kept (no longer in the template; --prune removes it) ({section})"
                )
                continue
            old = have.pop(name)
            changes.append(f"{name} pruned {old} ({section})")
            mutated = True
            meta = data.get(TS_PEER_META)
            if section == "peerDependencies" and isinstance(meta, dict):
                meta.pop(name, None)
        if added and was_sorted:
            data[section] = dict(sorted(have.items()))
    if not mutated:
        return current, changes
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n", changes


def _add_peer_meta(data: dict[str, Any], template: dict[str, Any], name: str) -> None:
    """Copy the template's ``peerDependenciesMeta`` entry (``optional``) for a newly added peer."""
    wanted = template.get(TS_PEER_META)
    if not isinstance(wanted, dict) or name not in wanted:
        return
    meta = data.setdefault(TS_PEER_META, {})
    if isinstance(meta, dict) and name not in meta:
        meta[name] = wanted[name]


# --- rust/Cargo.toml (text level) ----------------------------------------------------------------


@dataclass(frozen=True)
class TomlEntry:
    """One ``key = value`` of a TOML file, with offsets into the text."""

    table: str
    key: tuple[str, ...]  # unquoted segments of a (possibly dotted) key
    lead: int  # start of the comment lines directly above the entry (else ``start``)
    start: int  # start of the entry's first line
    value_start: int
    value_end: int
    end: int  # just after the line that ends the value

    def raw(self, text: str) -> str:
        return text[self.value_start : self.value_end]


@dataclass
class TomlDoc:
    """Entries and the insertion point (end of the last entry or header) of every table."""

    text: str
    entries: list[TomlEntry] = field(default_factory=list)
    table_ends: dict[str, int] = field(default_factory=dict)

    def find(self, table: str, key: str) -> TomlEntry | None:
        return next((e for e in self.entries if e.table == table and e.key == (key,)), None)

    def in_table(self, table: str) -> list[TomlEntry]:
        return [e for e in self.entries if e.table == table]


def _unquote(part: str) -> str:
    if part.startswith('"'):
        return str(json.loads(part))
    if part.startswith("'"):
        return part[1:-1]
    return part


def _split_key(raw: str) -> tuple[str, ...]:
    return tuple(_unquote(part) for part in _KEY_PART_RE.findall(raw))


def _string_end(text: str, index: int) -> int:
    """Index after the TOML string starting at ``index`` (basic, literal or multi-line)."""
    for fence in ('"""', "'''"):
        if text.startswith(fence, index):
            close = text.find(fence, index + 3)
            return len(text) if close < 0 else close + 3
    quote = text[index]
    index += 1
    while index < len(text) and text[index] not in (quote, "\n"):
        index += 2 if quote == '"' and text[index] == "\\" else 1
    return min(index + 1, len(text))


def toml_value_end(text: str, index: int) -> int:
    """Index after the TOML value starting at ``index`` (arrays may span lines and hold comments)."""
    if index >= len(text):
        return index
    if text[index] in "\"'":
        return _string_end(text, index)
    if text[index] in "[{":
        depth = 0
        while index < len(text):
            char = text[index]
            if char in "\"'":
                index = _string_end(text, index)
                continue
            if char == "#":
                newline = text.find("\n", index)
                index = len(text) if newline < 0 else newline
                continue
            if char in "[{":
                depth += 1
            elif char in "]}":
                depth -= 1
                if depth == 0:
                    return index + 1
            index += 1
        return index
    end = index
    while end < len(text) and text[end] not in "#\n":
        end += 1
    return index + len(text[index:end].rstrip())


def parse_toml(text: str) -> TomlDoc:
    """The entries of ``text`` (enough TOML for Cargo manifests: tables, keys, multi-line arrays)."""
    doc = TomlDoc(text, table_ends={"": 0})
    table = ""
    pos = 0
    lead: int | None = None
    while pos < len(text):
        newline = text.find("\n", pos)
        line_end = len(text) if newline < 0 else newline + 1
        line = text[pos:line_end].strip()
        if not line:
            lead = None
        elif line.startswith("#"):
            lead = pos if lead is None else lead
        elif line.startswith("[") and (header := _HEADER_RE.match(line)) is not None:
            table = (
                ".".join(_split_key(header.group(2))) if header.group(1) is None else f"[{header.group(2)}]"
            )
            doc.table_ends.setdefault(table, line_end)
            lead = None
        elif (key := _KEY_RE.match(text, pos)) is not None and key.end() <= line_end:
            value_start = key.end()
            value_end = toml_value_end(text, value_start)
            newline = text.find("\n", value_end)
            end = len(text) if newline < 0 else newline + 1
            doc.entries.append(
                TomlEntry(table, _split_key(key.group(1)), pos if lead is None else lead, pos, value_start,
                          value_end, end)
            )  # fmt: skip
            doc.table_ends[table] = end
            lead = None
            line_end = end
        else:
            lead = None
        pos = line_end
    return doc


def _split_items(inner: str) -> list[str]:
    """Top-level comma-separated items of an array or inline-table body (comments dropped)."""
    items: list[str] = []
    depth = 0
    current: list[str] = []
    index = 0
    while index < len(inner):
        char = inner[index]
        if char in "\"'":
            end = _string_end(inner, index)
            current.append(inner[index:end])
            index = end
            continue
        if char == "#":
            newline = inner.find("\n", index)
            index = len(inner) if newline < 0 else newline
            continue
        if char in "[{":
            depth += 1
        elif char in "]}":
            depth -= 1
        if char == "," and depth == 0:
            items.append("".join(current).strip())
            current = []
        else:
            current.append(char)
        index += 1
    items.append("".join(current).strip())
    return [item for item in items if item]


def parse_string(raw: str) -> str | None:
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] == "'":
        return raw[1:-1]
    if len(raw) >= 2 and raw[0] == raw[-1] == '"':
        try:
            return str(json.loads(raw))
        except json.JSONDecodeError:
            return None
    return None


def parse_string_array(raw: str) -> list[str] | None:
    raw = raw.strip()
    if not (raw.startswith("[") and raw.endswith("]")):
        return None
    values = [parse_string(item) for item in _split_items(raw[1:-1])]
    return None if any(v is None for v in values) else [v for v in values if v is not None]


def format_array(values: list[str], *, multiline: bool = False) -> str:
    if multiline:
        return "[\n" + "".join(f"    {json.dumps(v)},\n" for v in values) + "]"
    return "[" + ", ".join(json.dumps(v) for v in values) + "]"


@dataclass
class DepSpec:
    """A dependency value: a bare version string or an inline table."""

    version: str | None
    features: list[str] | None
    pairs: list[tuple[str, str]] | None  # (raw key, raw value) of an inline table; None for a string

    def raw_value(self, key: str) -> str | None:
        return next((v for k, v in self.pairs or [] if _split_key(k) == (key,)), None)


def dep_spec(raw: str) -> DepSpec | None:
    raw = raw.strip()
    if raw.startswith(("'", '"')):
        version = parse_string(raw)
        return None if version is None else DepSpec(version, None, None)
    if not (raw.startswith("{") and raw.endswith("}")):
        return None
    pairs: list[tuple[str, str]] = []
    for item in _split_items(raw[1:-1]):
        match = _KEY_RE.match(item)
        if match is None:
            return None
        pairs.append((match.group(1), item[match.end() :].strip()))
    spec = DepSpec(None, None, pairs)
    version_raw = spec.raw_value("version")
    spec.version = parse_string(version_raw) if version_raw is not None else None
    features_raw = spec.raw_value("features")
    spec.features = parse_string_array(features_raw) if features_raw is not None else None
    return spec


def format_inline_table(pairs: list[tuple[str, str]]) -> str:
    return "{ " + ", ".join(f"{key} = {value}" for key, value in pairs) + " }"


def _set_pair(pairs: list[tuple[str, str]], key: str, value: str) -> list[tuple[str, str]]:
    if any(_split_key(k) == (key,) for k, _ in pairs):
        return [(k, value if _split_key(k) == (key,) else v) for k, v in pairs]
    return [*pairs, (key, value)]


def align_dependency(crate: str, current_raw: str, template_raw: str) -> tuple[str | None, list[str]]:
    """New raw value for a crate present in both files (``None``: keep), and the change lines."""
    tpl, have = dep_spec(template_raw), dep_spec(current_raw)
    if tpl is None or tpl.version is None:
        return None, []
    if have is None:
        return None, [f"{crate} kept (value not understood; align it by hand)"]
    if have.version is None:
        return None, [f"{crate} kept (no version: path or git dependency)"]
    if is_newer(have.version, tpl.version):
        return None, [f"{crate} {have.version} kept (newer than the template's {tpl.version})"]
    changes: list[str] = []
    if have.version != tpl.version:
        changes.append(f"{crate} {have.version} -> {tpl.version}")
    features: list[str] | None = None
    if tpl.features is not None:
        retired = RETIRED_RUST_FEATURES.get(crate, frozenset())
        extras = [f for f in have.features or [] if f not in tpl.features and f not in retired]
        merged = tpl.features + extras
        if have.features is None or set(have.features) != set(merged):
            features = merged
            kept = f" (kept service features: {', '.join(extras)})" if extras else ""
            old = ", ".join(have.features or [])
            changes.append(f"{crate} features [{old}] -> [{', '.join(merged)}]{kept}")
    if not changes:
        return None, []
    version_raw = tpl.raw_value("version") if tpl.pairs is not None else template_raw.strip()
    assert version_raw is not None  # tpl.version is set, so the template has a version
    features_raw = None
    if features is not None:
        same = features == tpl.features and tpl.raw_value("features") is not None
        features_raw = tpl.raw_value("features") if same else format_array(features)
    if have.pairs is None:
        if features_raw is None:
            return version_raw, changes
        return format_inline_table([("version", version_raw), ("features", features_raw)]), changes
    pairs = _set_pair(have.pairs, "version", version_raw)
    if features_raw is not None:
        pairs = _set_pair(pairs, "features", features_raw)
    return format_inline_table(pairs), changes


def _table_form_crates(doc: TomlDoc) -> set[tuple[str, str]]:
    """``(table, crate)`` of crates written as ``[dependencies.x]`` tables or dotted keys."""
    found: set[tuple[str, str]] = set()
    for table in doc.table_ends:
        base, _, crate = table.rpartition(".")
        if base and DEP_TABLE_RE.match(base) and not DEP_TABLE_RE.match(table):
            found.add((base, crate))
    found |= {(e.table, e.key[0]) for e in doc.entries if len(e.key) > 1 and DEP_TABLE_RE.match(e.table)}
    return found


def align_cargo_toml(current: str, template: str) -> tuple[str, list[str]]:
    """``current`` with the template's crate versions/features and ``[features]``, and the changes."""
    have, tpl = parse_toml(current), parse_toml(template)
    table_form = _table_form_crates(have)
    replacements: list[tuple[int, int, str]] = []
    additions: dict[str, list[str]] = {}
    changes: list[str] = []

    def add(table: str, entry: TomlEntry) -> None:
        chunk = template[entry.lead : entry.end]
        additions.setdefault(table, []).append(chunk if chunk.endswith("\n") else chunk + "\n")

    for entry in tpl.entries:
        if len(entry.key) != 1:
            continue
        name, table = entry.key[0], entry.table
        current_entry = have.find(table, name)
        if DEP_TABLE_RE.match(table):
            if current_entry is not None:
                new_raw, lines = align_dependency(name, current_entry.raw(current), entry.raw(template))
                changes += [f"{line} ({table})" for line in lines]
                if new_raw is not None:
                    replacements.append((current_entry.value_start, current_entry.value_end, new_raw))
            elif (table, name) in table_form:
                changes.append(f"{name} kept (table form; align it by hand) ({table})")
            else:
                spec = dep_spec(entry.raw(template))
                version = spec.version if spec is not None and spec.version is not None else "?"
                changes.append(f"{name} added {version} ({table})")
                add(table, entry)
        elif table == FEATURES_TABLE:
            wanted = parse_string_array(entry.raw(template))
            if current_entry is None:
                changes.append(f"[features] {name} added = {format_array(wanted or [])}")
                add(table, entry)
                continue
            old_raw = current_entry.raw(current)
            old = parse_string_array(old_raw)
            if wanted is None or old is None:
                continue
            if name == "default":
                missing = [f for f in wanted if f not in old]
                if missing:
                    new_raw = format_array(old + missing, multiline="\n" in old_raw)
                    changes.append(f"[features] default += {', '.join(missing)}")
                    replacements.append((current_entry.value_start, current_entry.value_end, new_raw))
            elif old != wanted:
                changes.append(f"[features] {name} [{', '.join(old)}] -> [{', '.join(wanted)}]")
                replacements.append((current_entry.value_start, current_entry.value_end, entry.raw(template)))

    edits = list(replacements)
    tail = ""
    for table, chunks in additions.items():
        body = "".join(chunks)
        if table in have.table_ends:
            offset = have.table_ends[table]
            prefix = "" if offset == 0 or current[offset - 1] == "\n" else "\n"
            edits.append((offset, offset, prefix + body))
        else:
            tail += f"\n[{table}]\n{body}"
    text = current
    for start, end, new in sorted(edits, key=lambda edit: edit[0], reverse=True):
        text = text[:start] + new + text[end:]
    if tail:
        text = text + ("" if text.endswith("\n") else "\n") + tail if text else tail.lstrip("\n")
    return text, changes


# --- command -------------------------------------------------------------------------------------


def deps(kit: Kit, dest: Path, *, dry_run: bool = False, prune: bool = False) -> DepsReport:
    """Align ``typescript/package.json`` and ``rust/Cargo.toml`` of ``dest`` with the template."""
    files = render_repo(kit, dest).files
    report = DepsReport()
    for rel in (PACKAGE_JSON, CARGO_TOML):
        item = files.get(rel)
        if item is None:
            continue
        target = dest / rel
        if target.is_symlink() or not target.is_file():
            report.lines.append(f"deps: {rel}: not in the repository (skipped)")
            continue
        current = target.read_text(encoding="utf-8")
        template = item.data.decode("utf-8")
        if rel == PACKAGE_JSON:
            try:
                json.loads(template)
            except json.JSONDecodeError as exc:
                raise GenerateError(f"rendered template {rel} is not valid JSON: {exc}") from exc
            try:
                new_text, changes = align_package_json(current, template, prune=prune)
            except ValueError as exc:  # json.JSONDecodeError is a ValueError
                report.lines.append(f"deps: {rel}: not a valid package.json ({exc}); skipped")
                continue
        else:
            new_text, changes = align_cargo_toml(current, template)
        report.lines += [f"deps: {rel}: {change}" for change in changes]
        if new_text != current:
            report.changed.append(rel)
            if not dry_run:
                target.write_text(new_text, encoding="utf-8")
    return report
