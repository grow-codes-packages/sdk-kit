from __future__ import annotations

import json
from pathlib import Path

import pytest

from sdk_kit.cli import main
from sdk_kit.deps import (
    CARGO_TOML,
    PACKAGE_JSON,
    align_cargo_toml,
    align_dependency,
    align_package_json,
    dep_spec,
    deps,
    format_array,
    is_newer,
    parse_string,
    parse_string_array,
    parse_toml,
    toml_value_end,
    version_key,
)
from sdk_kit.generate import GenerateError, new
from sdk_kit.kit import Kit
from sdk_kit.services import Service
from tests.conftest import STUB_SERVICES, write

ALPHA = Service.from_dict(STUB_SERVICES[0])
BETA = Service.from_dict(STUB_SERVICES[1])


def pkg(**sections: dict[str, str]) -> str:
    return json.dumps({"name": "x", "version": "1.0.0", **sections}, indent=2) + "\n"


# --- versions --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("spec", "key"),
    [
        ("^1.9.1", (1, 9, 1)),
        ("~6.0.3", (6, 0, 3)),
        (">=4.18.0", (4, 18, 0)),
        ("0.31", (0, 31, 0)),
        ("2", (2, 0, 0)),
        ("v1.2.3", (1, 2, 3)),
        ("workspace:*", None),
        ("latest", None),
    ],
)
def test_version_key(spec: str, key: tuple[int, int, int] | None) -> None:
    assert version_key(spec) == key


def test_is_newer() -> None:
    assert is_newer("^2.0.0", "^1.9.0")
    assert not is_newer("^1.9.0", "^1.9.0")
    assert not is_newer("0.31", "0.33")
    assert not is_newer("latest", "^1.0.0")
    assert not is_newer("^1.0.0", "*")


# --- package.json ----------------------------------------------------------------------------------


def test_package_json_updates_adds_and_keeps_others() -> None:
    current = pkg(
        dependencies={"a": "^1.0.0", "mine": "^9.0.0", "z": "^1.0.0"},
        devDependencies={"t": "~6.0.3", "newer": "^5.0.0"},
    )
    template = pkg(
        dependencies={"a": "^2.0.0", "b": "^1.0.0"},
        devDependencies={"t": "~6.0.3", "newer": "^4.0.0", "u": "^1.0.0"},
    )
    text, changes = align_package_json(current, template)
    data = json.loads(text)
    assert data["dependencies"] == {"a": "^2.0.0", "b": "^1.0.0", "mine": "^9.0.0", "z": "^1.0.0"}
    assert list(data["devDependencies"]) == ["t", "newer", "u"]  # unsorted section: appended
    assert data["devDependencies"]["newer"] == "^5.0.0"
    assert changes == [
        "a ^1.0.0 -> ^2.0.0 (dependencies)",
        "b added ^1.0.0 (dependencies)",
        "newer ^5.0.0 kept (newer than the template's ^4.0.0) (devDependencies)",
        "u added ^1.0.0 (devDependencies)",
    ]
    assert text.endswith("}\n") and '\n  "name": "x",' in text


def test_package_json_unchanged_keeps_text() -> None:
    current = '{"dependencies": {"a": "^1.0.0"}}'
    text, changes = align_package_json(current, pkg(dependencies={"a": "^1.0.0"}, peerDependencies={}))
    assert (text, changes) == (current, [])


def test_package_json_prune_and_peer_meta() -> None:
    current = pkg(
        dependencies={"@opentelemetry/sdk-trace-base": "^2.0.0", "keep-me": "^1.0.0"},
        peerDependencies={"@opentelemetry/sdk-trace-node": "^2.0.0"},
    )
    data = json.loads(current)
    data["peerDependenciesMeta"] = {"@opentelemetry/sdk-trace-node": {"optional": True}}
    current = json.dumps(data, indent=2) + "\n"
    template = json.loads(pkg(dependencies={"x": "^1.0.0"}, peerDependencies={"pino": ">=9.0.0"}))
    template["peerDependenciesMeta"] = {"pino": {"optional": True}}
    tpl_text = json.dumps(template)
    kept_text, kept = align_package_json(current, tpl_text)
    assert "@opentelemetry/sdk-trace-base" in json.loads(kept_text)["dependencies"]
    assert (
        "@opentelemetry/sdk-trace-base ^2.0.0 kept (no longer in the template; --prune removes it) "
        "(dependencies)" in kept
    )
    text, changes = align_package_json(current, tpl_text, prune=True)
    result = json.loads(text)
    assert result["dependencies"] == {"keep-me": "^1.0.0", "x": "^1.0.0"}  # sorted section stays sorted
    assert result["peerDependencies"] == {"pino": ">=9.0.0"}
    assert result["peerDependenciesMeta"] == {"pino": {"optional": True}}
    assert "@opentelemetry/sdk-trace-base pruned ^2.0.0 (dependencies)" in changes
    assert "@opentelemetry/sdk-trace-node pruned ^2.0.0 (peerDependencies)" in changes


def test_package_json_new_section_and_meta_edge_cases() -> None:
    template = json.loads(pkg(peerDependencies={"pino": ">=9.0.0", "express": ">=4.0.0"}))
    template["peerDependenciesMeta"] = {"pino": {"optional": True}}
    current = json.loads(pkg())
    current["peerDependenciesMeta"] = {"pino": {"optional": False}}
    text, changes = align_package_json(json.dumps(current), json.dumps(template))
    data = json.loads(text)
    assert list(data)[-1] == "peerDependencies"
    assert data["peerDependenciesMeta"] == {"pino": {"optional": False}}  # existing meta kept
    assert changes == ["pino added >=9.0.0 (peerDependencies)", "express added >=4.0.0 (peerDependencies)"]
    template["peerDependenciesMeta"] = "broken"
    text, _ = align_package_json(pkg(), json.dumps(template))
    assert "peerDependenciesMeta" not in json.loads(text)


def test_package_json_odd_sections() -> None:
    current = json.dumps({"dependencies": ["not", "an", "object"]})
    text, changes = align_package_json(current, pkg(dependencies={"a": "^1.0.0"}))
    assert text == current and changes == ["dependencies is not an object (skipped)"]
    with pytest.raises(ValueError, match="not a JSON object"):
        align_package_json("[]", pkg())
    text, changes = align_package_json(pkg(dependencies={"a": "^1"}), pkg(dependencies={"a": 1}))  # type: ignore[dict-item]
    assert json.loads(text)["dependencies"] == {"a": 1} and changes == ["a ^1 -> 1 (dependencies)"]


# --- TOML scanning ---------------------------------------------------------------------------------


CARGO = """# Created by sdk-kit 0.1.0
[package]
name = "grow-x"

[features]
default = ["a"]
# doc for b
b = ["dep:b"]

[dependencies]
serde = { version = "1.0", features = ["derive"] } # pinned
"quoted" = 'lit # not a comment'
multi = { version = "1.0", features = [
    "x", # first
    "y",
] }
dotted.version = "1.0"
text = \"\"\"
two lines\"\"\"

[dependencies.tablecrate]
version = "1.0"

[[bin]]
name = "tool"

[target.'cfg(unix)'.dependencies]
nix = "0.29"
"""


def test_parse_toml_entries_and_tables() -> None:
    doc = parse_toml(CARGO)
    keys = [(e.table, e.key) for e in doc.entries]
    assert keys == [
        ("package", ("name",)),
        ("features", ("default",)),
        ("features", ("b",)),
        ("dependencies", ("serde",)),
        ("dependencies", ("quoted",)),
        ("dependencies", ("multi",)),
        ("dependencies", ("dotted", "version")),
        ("dependencies", ("text",)),
        ("dependencies.tablecrate", ("version",)),
        ("[bin]", ("name",)),
        ("target.cfg(unix).dependencies", ("nix",)),
    ]
    b = doc.find("features", "b")
    assert b is not None and CARGO[b.lead : b.end] == '# doc for b\nb = ["dep:b"]\n'
    serde = doc.find("dependencies", "serde")
    assert serde is not None and serde.raw(CARGO) == '{ version = "1.0", features = ["derive"] }'
    quoted = doc.find("dependencies", "quoted")
    assert quoted is not None and quoted.raw(CARGO) == "'lit # not a comment'"
    multi = doc.find("dependencies", "multi")
    assert multi is not None and multi.raw(CARGO).endswith("] }") and CARGO[multi.end - 4 :].startswith("] }")
    assert doc.find("dependencies", "missing") is None
    assert [e.key for e in doc.in_table("features")] == [("default",), ("b",)]


def test_toml_value_end_edge_cases() -> None:
    assert toml_value_end("x = ", 4) == 4
    assert toml_value_end("1.0 # c\n", 0) == 3
    assert toml_value_end('"a\\"b" rest', 0) == 6
    assert toml_value_end('"open', 0) == 5
    assert toml_value_end("'''never closed", 0) == len("'''never closed")
    assert toml_value_end("[1, [2]", 0) == len("[1, [2]")
    assert toml_value_end("[1, # c", 0) == len("[1, # c")
    doc = parse_toml("a = 1\nnot a key line\n[weird\nb = 2")
    assert [e.key for e in doc.entries] == [("a",), ("b",)]
    assert doc.table_ends[""] == len("a = 1\nnot a key line\n[weird\nb = 2")


def test_string_and_array_parsing() -> None:
    assert parse_string('"a\\u0041"') == "aA"
    assert parse_string("'raw\\n'") == "raw\\n"
    assert parse_string('"bad\\q"') is None
    assert parse_string("1.0") is None
    assert parse_string_array("[\"a\", 'b', # c\n]") == ["a", "b"]
    assert parse_string_array("[1, 2]") is None
    assert parse_string_array('"a"') is None
    assert format_array(["a"], multiline=True) == '[\n    "a",\n]'


def test_dep_spec() -> None:
    bare = dep_spec('"1.0"')
    assert bare is not None and bare.version == "1.0" and bare.pairs is None
    table = dep_spec('{ version = "1.0", "features" = ["x"], optional = true }')
    assert table is not None and table.features == ["x"] and table.raw_value("optional") == "true"
    assert dep_spec('"bad\\q"') is None
    assert dep_spec("true") is None
    assert dep_spec("{ = 1 }") is None
    path = dep_spec('{ path = "../x" }')
    assert path is not None and path.version is None and path.features is None


# --- crates ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("crate", "current", "template", "expected", "changes"),
    [
        ("a", '"1.0"', '"1.2"', '"1.2"', ["a 1.0 -> 1.2"]),
        ("a", '"1.2"', '"1.2"', None, []),
        ("a", '"2.0"', '"1.2"', None, ["a 2.0 kept (newer than the template's 1.2)"]),
        ("a", "true", '"1.2"', None, ["a kept (value not understood; align it by hand)"]),
        ("a", '{ path = "x" }', '"1.2"', None, ["a kept (no version: path or git dependency)"]),
        ("a", '"1.0"', '{ path = "x" }', None, []),
        (
            "a",
            '"1.0"',
            '{ version = "1.2", default-features = false, features = ["x"] }',
            '{ version = "1.2", features = ["x"] }',
            ["a 1.0 -> 1.2", "a features [] -> [x]"],
        ),
        (
            "a",
            '{ version = "1.0", optional = true }',
            '{ version = "1.2" }',
            '{ version = "1.2", optional = true }',
            ["a 1.0 -> 1.2"],
        ),
        (
            "a",
            '{ version = "1.2", optional = true }',
            '{ version = "1.2", features = ["x"] }',
            '{ version = "1.2", optional = true, features = ["x"] }',
            ["a features [] -> [x]"],
        ),
        (
            "otlp",
            '{ version = "0.31", features = ["trace", "http-json"] }',
            '{ version = "0.33", features = ["trace", "tls"] }',
            '{ version = "0.33", features = ["trace", "tls", "http-json"] }',
            ["otlp 0.31 -> 0.33", "otlp features [trace, http-json] -> [trace, tls, http-json] (kept service "
             "features: http-json)"],
        ),
        (
            "reqwest",
            '{ version = "0.12", default-features = false, features = ["rustls-tls-native-roots", "json"] }',
            '{ version = "0.13", default-features = false, features = ["rustls", "json"] }',
            '{ version = "0.13", default-features = false, features = ["rustls", "json"] }',
            ["reqwest 0.12 -> 0.13", "reqwest features [rustls-tls-native-roots, json] -> [rustls, json]"],
        ),
        (
            "a",
            '{ version = "1.0", features = ["y", "x"] }',
            '{ version = "1.0", features = ["x", "y"] }',
            None,
            [],
        ),
    ],
)  # fmt: skip
def test_align_dependency(
    crate: str, current: str, template: str, expected: str | None, changes: list[str]
) -> None:
    assert align_dependency(crate, current, template) == (expected, changes)


TEMPLATE_CARGO = """[package]
name = "grow-x"

[features]
default = [
    "a",
    "otlp-tls",
]
otlp-tls = ["otlp/tls-roots", "otlp/tls-ring"]
# new feature
fresh = []
weird = 1

[dependencies]
serde = { version = "1.1", features = ["derive"] }
# brand new crate
newcrate = "0.2"
tablecrate = "2.0"
dotted = "2.0"
oddtemplate = { path = "x" }

[dev-dependencies]
wiremock = "0.6"

[build-dependencies]
cc = "1.0"
"""

SERVICE_CARGO = """[package]
name = "grow-x"

[features]
default = ["a", "mine"]
otlp-tls = ["otlp/tls-roots"]
weird = ["x"]
mine = []

[dependencies]
serde = { version = "1.0", features = ["derive"] }
mine = "3.0"
dotted.version = "1.0"
oddtemplate = "1.0"

[dependencies.tablecrate]
version = "1.0"

[dev-dependencies]
wiremock = "0.6\""""


def test_align_cargo_toml() -> None:
    text, changes = align_cargo_toml(SERVICE_CARGO, TEMPLATE_CARGO)
    assert changes == [
        "[features] default += otlp-tls",
        "[features] otlp-tls [otlp/tls-roots] -> [otlp/tls-roots, otlp/tls-ring]",
        "[features] fresh added = []",
        "serde 1.0 -> 1.1 (dependencies)",
        "newcrate added 0.2 (dependencies)",
        "tablecrate kept (table form; align it by hand) (dependencies)",
        "dotted kept (table form; align it by hand) (dependencies)",
        "cc added 1.0 (build-dependencies)",
    ]  # oddtemplate: the template has no version; weird: not an array in the template
    assert 'default = ["a", "mine", "otlp-tls"]' in text
    assert (
        'otlp-tls = ["otlp/tls-roots", "otlp/tls-ring"]\nweird = ["x"]\nmine = []\n'
        "# new feature\nfresh = []\n" in text
    )
    assert 'serde = { version = "1.1", features = ["derive"] }' in text
    assert 'oddtemplate = "1.0"\n# brand new crate\nnewcrate = "0.2"\n\n[dependencies.tablecrate]' in text
    assert text.endswith('wiremock = "0.6"\n\n[build-dependencies]\ncc = "1.0"\n')
    assert parse_toml(text).find("dependencies", "mine") is not None
    again, more = align_cargo_toml(text, TEMPLATE_CARGO)
    assert again == text
    assert not [c for c in more if "->" in c or "added" in c or "+=" in c]


def test_align_cargo_toml_multiline_default_and_missing_tables() -> None:
    service = '[features]\ndefault = [\n    "a",\n]\n[dependencies]\nx = "1"'
    template = (
        '[features]\ndefault = ["a", "b"]\n[dependencies]\nx = "1"\ny = "2"\n[dev-dependencies]\nz = "3"\n'
    )
    text, changes = align_cargo_toml(service, template)
    assert text == (
        '[features]\ndefault = [\n    "a",\n    "b",\n]\n[dependencies]\nx = "1"\ny = "2"\n'
        '\n[dev-dependencies]\nz = "3"\n'
    )
    assert changes == ["[features] default += b", "y added 2 (dependencies)", "z added 3 (dev-dependencies)"]
    text, _ = align_cargo_toml("", 'a = "1"\n[dependencies]\nx = "1"')
    assert text == '[dependencies]\nx = "1"\n'  # root keys are not dependencies: never added
    text, _ = align_cargo_toml('a = "1"', '[dependencies]\nx = "1"')
    assert text == 'a = "1"\n\n[dependencies]\nx = "1"\n'


# --- command ---------------------------------------------------------------------------------------

TS_TEMPLATE = """{
  "name": "@grow-codes/__KEY__",
  "dependencies": {
    // @sdk-kit:if tracing
    "otel": "^3.0.0",
    // @sdk-kit:endif
    "undici": "^8.0.0"
  },
  "devDependencies": {
    "typescript": "~6.0.3"
  }
}
"""

RUST_TEMPLATE = """# Created by sdk-kit
[package]
name = "grow-__KEY__"

[dependencies]
reqwest = { version = "0.13", features = ["rustls"] }
# @sdk-kit:if tracing
opentelemetry = "0.33"
# @sdk-kit:endif
"""


@pytest.fixture
def deps_kit(kit: Kit) -> Kit:
    write(kit.template / "typescript" / "package.json", TS_TEMPLATE)
    write(kit.template / "rust" / "Cargo.toml", RUST_TEMPLATE)
    return kit


def _downgrade(dest: Path) -> None:
    ts = dest / PACKAGE_JSON
    ts.write_text(
        ts.read_text().replace("^8.0.0", "^7.0.0").replace('"typescript"', '"mine": "1.0.0", "typescript"')
    )
    rs = dest / CARGO_TOML
    rs.write_text(
        rs.read_text().replace('"0.13", features = ["rustls"]', '"0.12", features = ["rustls-tls"]')
    )


def test_deps_aligns_files(deps_kit: Kit, tmp_path: Path) -> None:
    dest = tmp_path / "alpha"
    new(deps_kit, ALPHA, dest)
    assert "otel" not in (dest / PACKAGE_JSON).read_text()  # secrets only: no tracing deps
    _downgrade(dest)
    before = (dest / PACKAGE_JSON).read_text(), (dest / CARGO_TOML).read_text()
    dry = deps(deps_kit, dest, dry_run=True)
    assert dry.changed == [PACKAGE_JSON, CARGO_TOML]
    assert dry.lines == [
        "deps: typescript/package.json: undici ^7.0.0 -> ^8.0.0 (dependencies)",
        "deps: rust/Cargo.toml: reqwest 0.12 -> 0.13 (dependencies)",
        "deps: rust/Cargo.toml: reqwest features [rustls-tls] -> [rustls] (dependencies)",
    ]
    assert ((dest / PACKAGE_JSON).read_text(), (dest / CARGO_TOML).read_text()) == before
    report = deps(deps_kit, dest)
    assert report.lines == dry.lines
    data = json.loads((dest / PACKAGE_JSON).read_text())
    assert data["dependencies"] == {"undici": "^8.0.0"} and data["devDependencies"]["mine"] == "1.0.0"
    assert 'reqwest = { version = "0.13", features = ["rustls"] }' in (dest / CARGO_TOML).read_text()
    assert deps(deps_kit, dest).changed == []


def test_deps_uses_repo_categories(deps_kit: Kit, tmp_path: Path) -> None:
    dest = tmp_path / "beta"
    new(deps_kit, BETA, dest)
    (dest / PACKAGE_JSON).write_text(pkg(dependencies={"undici": "^8.0.0"}))
    rs = dest / CARGO_TOML
    rs.write_text(rs.read_text().replace('opentelemetry = "0.33"\n', ""))
    report = deps(deps_kit, dest)
    assert report.lines == [
        "deps: typescript/package.json: otel added ^3.0.0 (dependencies)",
        "deps: typescript/package.json: typescript added ~6.0.3 (devDependencies)",
        "deps: rust/Cargo.toml: opentelemetry added 0.33 (dependencies)",
    ]


def test_deps_missing_and_invalid_files(deps_kit: Kit, tmp_path: Path) -> None:
    dest = tmp_path / "alpha"
    new(deps_kit, ALPHA, dest)
    (dest / CARGO_TOML).unlink()
    (dest / PACKAGE_JSON).write_text("{ not json")
    report = deps(deps_kit, dest)
    assert report.changed == []
    assert report.lines[0].startswith("deps: typescript/package.json: not a valid package.json (")
    assert report.lines[1] == "deps: rust/Cargo.toml: not in the repository (skipped)"
    (deps_kit.template / "rust" / "Cargo.toml").unlink()
    write(deps_kit.template / "typescript" / "package.json", "{ broken")
    with pytest.raises(GenerateError, match=r"rendered template typescript/package\.json is not valid JSON"):
        deps(deps_kit, dest)


def test_cli_deps(deps_kit: Kit, tmp_path: Path) -> None:
    import io

    dest = tmp_path / "alpha"
    new(deps_kit, ALPHA, dest)

    def run(*args: str) -> tuple[int, str]:
        out, err = io.StringIO(), io.StringIO()
        code = main(["--kit-root", str(deps_kit.root), "deps", "--dest", str(dest), *args], out=out, err=err)
        return code, out.getvalue()

    assert run() == (0, "deps done: changed nothing\n")
    _downgrade(dest)
    code, out = run("--dry-run")
    assert code == 0 and "undici ^7.0.0 -> ^8.0.0" in out
    assert out.endswith("deps (dry run) done: would change typescript/package.json, rust/Cargo.toml\n")
    code, out = run("--prune")
    assert code == 0 and out.endswith("deps done: changed typescript/package.json, rust/Cargo.toml\n")


def test_deps_without_template_manifests(kit: Kit, tmp_path: Path) -> None:
    dest = tmp_path / "alpha"
    new(kit, ALPHA, dest)
    assert deps(kit, dest).lines == []


def test_align_cargo_toml_ignores_dotted_template_keys() -> None:
    text, changes = align_cargo_toml('[dependencies]\nx = "1"\n', '[dependencies]\nx.version = "2"\n')
    assert (text, changes) == ('[dependencies]\nx = "1"\n', [])
