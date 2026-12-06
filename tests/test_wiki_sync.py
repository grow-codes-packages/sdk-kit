"""The generated wiki sync script (template/common/.github/scripts/wiki-sync.py)."""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

from tests.conftest import REPO_ROOT, write

SCRIPT = REPO_ROOT / "template" / "common" / ".github" / "scripts" / "wiki-sync.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("sdk_kit_wiki_sync", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve their module through sys.modules
    # never leave template/common/.github/scripts/__pycache__ behind (it would be rendered)
    write_bytecode, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = write_bytecode
    return module


ws = _load()
CTX = ws.Context("grow-codes-packages/demo", "main", "https://github.com", "https://example.test/demo/")

MKDOCS = """site_name: Demo SDK
site_url: https://example.test/demo/
nav:
  - Overview: index.md
  - Install: install.md
  # @sdk-kit:if secrets
  - Guides:
      - Getting started: guides/getting-started.md
      - guides/advanced.md
  - "API: reference": api.md
  - Missing: missing.md
  - Source: https://github.com/grow-codes-packages/demo
markdown_extensions:
  - admonition
"""

PAGES = {
    "docs/index.md": "Home",
    "docs/install.md": "Install",
    "docs/docker-testing.md": "Docker-Testing",
    "docs/guides/index.md": "Guides",
    "docs/guides/getting-started.md": "Guides-Getting-Started",
}


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    write(root / "mkdocs.yml", MKDOCS)
    write(root / "README.md", "# Demo\n\nSee [the docs](docs/index.md).\n")
    write(
        root / "docs" / "index.md",
        "# Demo\n\n[Install](install.md) and [guide](guides/getting-started.md).\n",
    )
    write(root / "docs" / "install.md", '# Install\n\n=== "Go"\n\n    ```sh\n    go get x\n    ```\n')
    write(root / "docs" / "api.md", "# API\n\n::: grow_demo\n")
    write(root / "docs" / "guides" / "getting-started.md", "# Start\n\nBack [home](../index.md#top).\n")
    write(root / "docs" / "guides" / "advanced.md", "# Advanced\n")
    write(root / "docs" / ".overrides" / "partials" / "x.md", "theme partial\n")
    write(root / "docs" / "requirements.txt", "mkdocs\n")
    return root


# --------------------------------------------------------------------------- page names


@pytest.mark.parametrize(
    ("rel", "name"),
    [
        ("index.md", "Home"),
        ("README.md", "Home"),
        ("install.md", "Install"),
        ("docker-testing.md", "Docker-Testing"),
        ("hooks_and_logger.md", "Hooks-And-Logger"),
        ("openBao.md", "OpenBao"),
        ("guides/index.md", "Guides"),
        ("guides/getting-started.md", "Guides-Getting-Started"),
    ],
)
def test_page_name(rel: str, name: str) -> None:
    assert ws.page_name(rel) == name


def test_collect_pages_skips_hidden_folders_and_prefers_index(repo: Path) -> None:
    write(repo / "docs" / "README.md", "# Readme in docs\n")
    pages = ws.collect_pages(repo, "docs")
    assert pages == {
        "docs/api.md": "Api",
        "docs/guides/advanced.md": "Guides-Advanced",
        "docs/guides/getting-started.md": "Guides-Getting-Started",
        "docs/index.md": "Home",
        "docs/install.md": "Install",
    }


def test_collect_pages_falls_back_to_the_readme(tmp_path: Path) -> None:
    write(tmp_path / "README.md", "# Demo\n")
    write(tmp_path / "docs" / "install.md", "# Install\n")
    assert ws.collect_pages(tmp_path, "docs") == {"docs/install.md": "Install", "README.md": "Home"}
    assert ws.collect_pages(tmp_path, "nothing-here") == {"README.md": "Home"}


# --------------------------------------------------------------------------- links


def test_relative_links_become_wiki_links() -> None:
    text = (
        '[a](install.md) [b](install.md#pip "title") [c](guides/) [d](./docker-testing.md)\n'
        "[e](../python/README.md) ![logo](assets/logo.svg) [f](https://grow.codes) [g](#local)\n"
        "[h](mailto:x@y.z) [i](/absolute) [j](../../outside.md) [k](<docker-testing.md>)\n"
    )
    out = ws.rewrite_links(text, "docs/index.md", PAGES, CTX)
    assert out.splitlines() == [
        '[a](Install) [b](Install#pip "title") [c](Guides) [d](Docker-Testing)',
        "[e](https://github.com/grow-codes-packages/demo/blob/main/python/README.md) "
        "![logo](https://github.com/grow-codes-packages/demo/raw/main/docs/assets/logo.svg) "
        "[f](https://grow.codes) [g](#local)",
        "[h](mailto:x@y.z) [i](/absolute) [j](../../outside.md) [k](Docker-Testing)",
    ]


def test_links_in_code_are_left_alone() -> None:
    text = "```md\n[a](install.md)\n```\n`[b](install.md)` and [c](install.md)\n~~~~\n[d](install.md)\n~~~~\n"
    out = ws.rewrite_links(text, "docs/index.md", PAGES, CTX)
    assert out == (
        "```md\n[a](install.md)\n```\n`[b](install.md)` and [c](Install)\n~~~~\n[d](install.md)\n~~~~\n"
    )


def test_reference_definitions_and_readme_links() -> None:
    out = ws.rewrite_links("[x]: guides/getting-started.md#a\n", "docs/index.md", PAGES, CTX)
    assert out == "[x]: Guides-Getting-Started#a\n"
    out = ws.rewrite_links("[docs](docs/install.md) [lic](LICENSE)\n", "README.md", PAGES, CTX)
    assert out == "[docs](Install) [lic](https://github.com/grow-codes-packages/demo/blob/main/LICENSE)\n"
    # nested brackets in the label and an unknown page in a sub folder
    out = ws.rewrite_links("[see [1]](guides/other.md)\n", "docs/index.md", PAGES, CTX)
    assert out == "[see [1]](https://github.com/grow-codes-packages/demo/blob/main/docs/guides/other.md)\n"


# --------------------------------------------------------------------------- MkDocs syntax


def test_content_tabs_and_admonitions_become_plain_markdown() -> None:
    src = [
        "Intro",
        "",
        '=== "TypeScript"',
        "",
        "    ```ts",
        "    === not a tab inside code",
        "    ```",
        "",
        '    !!! warning "Careful"',
        "        Nested *body*.",
        "",
        "Outside",
        "!!! tip",
        "    One line.",
        '??? note "Collapsed"',
        "",
        "::: grow_demo",
    ]
    assert ws.convert_mkdocs(src, "https://example.test/demo/api/") == [
        "Intro",
        "",
        "**TypeScript**",
        "",
        "```ts",
        "=== not a tab inside code",
        "```",
        "",
        "> [!WARNING]",
        "> **Careful**",
        ">",
        "> Nested *body*.",
        "",
        "Outside",
        "> [!TIP]",
        "> One line.",
        "> [!NOTE]",
        "> **Collapsed**",
        "",
        "*API reference of `grow_demo`: see the [documentation site](https://example.test/demo/api/).*",
    ]


@pytest.mark.parametrize(
    ("rel", "url"),
    [("index.md", "https://s/"), ("api.md", "https://s/api/"), ("guides/index.md", "https://s/guides/")],
)
def test_site_page_url(rel: str, url: str) -> None:
    assert ws.site_page_url("https://s", rel) == url
    assert ws.site_page_url("", rel) == ""


# --------------------------------------------------------------------------- navigation


def test_sidebar_follows_the_mkdocs_nav(repo: Path) -> None:
    nav = ws.parse_nav(MKDOCS)
    assert nav[0] == ws.NavItem(0, "Overview", "index.md")
    assert nav[2] == ws.NavItem(0, "Guides", None)
    assert nav[4] == ws.NavItem(1, None, "guides/advanced.md")
    assert nav[5] == ws.NavItem(0, "API: reference", "api.md")
    pages = ws.collect_pages(repo, "docs")
    assert ws.sidebar(nav, pages, "docs") == (
        "- [Overview](Home)\n"
        "- [Install](Install)\n"
        "- **Guides**\n"
        "  - [Getting started](Guides-Getting-Started)\n"
        "  - [Guides Advanced](Guides-Advanced)\n"
        "- [API: reference](Api)\n"
        "- [Source](https://github.com/grow-codes-packages/demo)\n"
    )


def test_sidebar_without_nav_lists_every_page_home_first() -> None:
    assert ws.parse_nav("site_name: x\n") == []
    assert ws.sidebar([], {"docs/b.md": "Beta", "docs/index.md": "Home", "docs/a.md": "Alpha"}, "docs") == (
        "- [Home](Home)\n- [Alpha](Alpha)\n- [Beta](Beta)\n"
    )


def test_render_builds_pages_sidebar_and_footer(repo: Path) -> None:
    files = ws.render(repo, "docs", ws.Context("grow-codes-packages/demo"))
    assert sorted(files) == [
        "Api.md",
        "Guides-Advanced.md",
        "Guides-Getting-Started.md",
        "Home.md",
        "Install.md",
        "_Footer.md",
        "_Sidebar.md",
    ]
    home = files["Home.md"]
    assert home.startswith("<!-- Generated from docs/index.md by .github/scripts/wiki-sync.py")
    assert "[Install](Install) and [guide](Guides-Getting-Started)" in home
    assert "Back [home](Home#top)." in files["Guides-Getting-Started.md"]
    assert "**Go**" in files["Install.md"] and "\n```sh\ngo get x\n```\n" in files["Install.md"]
    assert "[documentation site](https://example.test/demo/api/)" in files["Api.md"]
    assert "Documentation site: <https://example.test/demo/>." in files["_Footer.md"]
    assert all(content.endswith("\n") for content in files.values())


def test_out_writes_a_preview(repo: Path, tmp_path: Path) -> None:
    out = tmp_path / "preview"
    assert ws.main(["--root", str(repo), "--repo", "grow-codes-packages/demo", "--out", str(out)]) == 0
    assert (out / "Home.md").is_file() and (out / "_Sidebar.md").is_file()


def test_repo_is_required(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    with pytest.raises(SystemExit):
        ws.main(["--root", str(repo), "--repo", ""])


# --------------------------------------------------------------------------- ownership


def test_apply_never_touches_pages_it_did_not_write(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    write(wiki / "Home.md", "Welcome to the demo wiki!\n")  # GitHub's placeholder: taken over
    write(wiki / "Install.md", "hand-written install notes\n")  # same name, made by hand: kept
    write(wiki / "Team-Notes.md", "notes\n")
    files = {"Home.md": "home\n", "Install.md": "install\n", "Errors.md": "errors\n"}

    dry = ws.apply(wiki, files, dry_run=True)
    assert (dry.written, dry.skipped) == (["Errors.md", "Home.md"], ["Install.md"])
    assert not (wiki / "Errors.md").exists() and not (wiki / ws.OWNED_LIST).exists()

    first = ws.apply(wiki, files)
    assert first.written == ["Errors.md", "Home.md"] and first.skipped == ["Install.md"]
    assert (wiki / "Install.md").read_text() == "hand-written install notes\n"
    assert ws.read_owned(wiki) == {"Errors.md", "Home.md"}

    # Errors.md is no longer generated: removed because it is ours; foreign pages stay.
    second = ws.apply(wiki, {"Home.md": "home v2\n"})
    assert second.written == ["Home.md"] and second.removed == ["Errors.md"]
    assert not (wiki / "Errors.md").exists()
    assert (wiki / "Team-Notes.md").read_text() == "notes\n"
    assert (wiki / "Install.md").read_text() == "hand-written install notes\n"
    assert ws.read_owned(wiki) == {"Home.md"}

    unchanged = ws.apply(wiki, {"Home.md": "home v2\n"})
    assert (unchanged.written, unchanged.removed, unchanged.skipped) == ([], [], [])

    taken = ws.apply(wiki, {"Home.md": "home v2\n", "Install.md": "install\n"}, take_over=True)
    assert taken.written == ["Install.md"]
    assert ws.read_owned(wiki) == {"Home.md", "Install.md"}


def test_apply_claims_a_hand_made_page_that_already_has_the_generated_text(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    write(wiki / "Api.md", "# API\r\n\r\nCalls.  \r\n\n")  # pushed by hand from the same docs
    write(wiki / "Client.md", "# Client\n\nedited by hand\n")
    files = {"Api.md": "# API\n\nCalls.\n", "Client.md": "# Client\n\ngenerated\n"}

    first = ws.apply(wiki, files)
    assert first.written == ["Api.md"] and first.skipped == ["Client.md"]
    assert (wiki / "Api.md").read_text() == "# API\n\nCalls.\n"
    assert (wiki / "Client.md").read_text() == "# Client\n\nedited by hand\n"
    assert ws.read_owned(wiki) == {"Api.md"}

    # Owned from now on: later doc changes reach the page.
    second = ws.apply(wiki, {"Api.md": "# API\n\nMore calls.\n", "Client.md": "# Client\n\ngenerated\n"})
    assert second.written == ["Api.md"] and second.skipped == ["Client.md"]
    assert ws.same_text("a \r\nb\n\n", "a\nb") and not ws.same_text("a\nb", "a\nc")


def test_owned_list_ignores_comments_paths_and_itself(tmp_path: Path) -> None:
    write(tmp_path / ws.OWNED_LIST, f"# comment\n\nHome.md\nsub/Page.md\n{ws.OWNED_LIST}\n")
    assert ws.read_owned(tmp_path) == {"Home.md"}
    assert ws.is_placeholder("  \n") and not ws.is_placeholder("Welcome!\nmore")


def test_git_never_shows_the_token() -> None:
    git = ws.Git("s3cr3t-token")
    header = git.env["GIT_CONFIG_VALUE_0"]
    assert header.startswith("AUTHORIZATION: basic ") and "s3cr3t-token" not in header
    assert git.env["GIT_CONFIG_KEY_0"] == "http.https://github.com/.extraheader"
    assert git.scrub(f"fatal: s3cr3t-token {header}") == "fatal: *** AUTHORIZATION: basic ***"
    assert "GIT_CONFIG_COUNT" not in ws.Git("").env


# --------------------------------------------------------------------------- end to end with a local wiki


def _git(*args: str, cwd: Path | None = None) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.test", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_sync_pushes_only_changes_to_the_wiki(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in ("GITHUB_TOKEN", "GITHUB_SHA", "GITHUB_ACTIONS"):
        monkeypatch.delenv(name, raising=False)
    remote = tmp_path / "demo.wiki.git"
    _git("init", "--quiet", "--bare", str(remote))
    seed = tmp_path / "seed"
    _git("clone", "--quiet", str(remote), str(seed))
    write(seed / "Home.md", "Welcome to the demo wiki!\n")
    write(seed / "Team-Notes.md", "kept\n")
    _git("add", "Home.md", "Team-Notes.md", cwd=seed)
    _git("commit", "--quiet", "-m", "init", cwd=seed)
    _git("push", "--quiet", "origin", "HEAD", cwd=seed)

    args = ["--root", str(repo), "--repo", "grow-codes-packages/demo", "--wiki-url", str(remote)]
    assert ws.main([*args, "--dry-run"]) == 0
    assert "would write: Home.md" in capsys.readouterr().out
    assert _git("--git-dir", str(remote), "rev-list", "--count", "HEAD").strip() == "1"

    assert ws.main(args) == 0
    assert "pushed" in capsys.readouterr().out
    check = tmp_path / "check"
    _git("clone", "--quiet", str(remote), str(check))
    assert (check / "Team-Notes.md").read_text() == "kept\n"
    assert "[Install](Install)" in (check / "Home.md").read_text()
    assert "Guides-Getting-Started.md" in (check / ws.OWNED_LIST).read_text()
    assert _git("log", "-1", "--format=%an %s", cwd=check).strip() == (
        "github-actions[bot] docs: sync from grow-codes-packages/demo"
    )

    assert ws.main(args) == 0
    assert "the wiki is up to date" in capsys.readouterr().out
    assert _git("--git-dir", str(remote), "rev-list", "--count", "HEAD").strip() == "2"


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_missing_wiki_is_a_notice(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_TOKEN", "s3cr3t-token")
    args = ["--root", str(repo), "--repo", "o/r", "--wiki-url", str(tmp_path / "none.wiki.git")]
    assert ws.main(args) == 0
    out = capsys.readouterr().out
    assert out.startswith("::notice title=wiki-sync::the wiki is not available")
    assert "s3cr3t-token" not in out
