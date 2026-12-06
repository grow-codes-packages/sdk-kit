# Workflows reference

Generated repositories keep their workflows tiny: `ci.yml`, `release.yml`, `docs.yml` and `wiki.yml`
call the reusable workflows of sdk-kit pinned to the moving major tag
(`uses: grow-codes-packages/sdk-kit/.github/workflows/<file>@v0`; the release job moves `v0` to each
new release, so a push to sdk-kit `main` never runs in a generated repository before it is
released). Third-party actions are pinned by full
commit SHA with the version in a comment; every job declares least-privilege `permissions`.

## Language pipelines

Each runs the language Makefile contract `deps lint build test coverage license pack` in the
language folder; the primary job then runs `make release-check` (registry metadata + dry-run
publish; skipped with a warning while a repository's Makefile has no such target).

| Workflow | Matrix (primary in bold) | Primary job extras |
| - | - | - |
| `lang-typescript.yml` | Node 22, **24** | artifacts `coverage-typescript`, `dist-typescript` |
| `lang-rust.yml` | **stable**, MSRV 1.88 (build + test) | cargo-llvm-cov, cargo-deny; artifacts `coverage-rust`, `dist-rust` |
| `lang-go.yml` | **1.26**, 1.27 | golangci-lint, go-licenses; artifact `coverage-go` |
| `lang-python.yml` | 3.10, **3.13**, 3.14 | artifacts `coverage-python`, `dist-python` |
| `lang-java.yml` | Temurin 17, **21**, 25 | artifacts `coverage-java`, `dist-java` |

Non-primary entries run `deps build test` (Go: also lint and coverage).

The TypeScript, Python and Java Makefiles are generated (sdk-kit owns them and `sdk-kit sync`
updates them). Every one has the shared targets plus `format` and `integration` (Java: `pack`, then
`integration/` with `-Dsdk.version=` the version of `pom.xml`), and two keep regions for the
service: `service-vars` (after the variables; overrides such as `LINT_PATHS := src tests`) and
`service-targets` (end of file; extra targets, or extra prerequisites of a shared target such as
`test: my-check`, which keeps its recipe).

| Input | Default | Meaning |
| - | - | - |
| `working-directory` | the language folder | folder with the package and its Makefile |
| `runs-on` | `ubuntu-24.04` | runner label |
| `source-artifact` | empty | artifact holding `source.tar` (a rendered repo) instead of a checkout — used by sdk-kit CI for the demo |
| `upload-artifacts` | `true` | upload coverage and package artifacts |

`coverage/summary.json` has the shape
`{"lines": {"covered", "total", "pct"}, "branches": {…} | null}`.

## `pr-title.yml`

Fails unless the pull request title is a Conventional Commit
(`<type>[(scope)][!]: <description>`, types `feat fix perf revert deps docs refactor test build ci
chore`). Squash merges take the PR title as commit message and release-please ignores any other
format, so a `GRO-123: …` title would release nothing. Reads the current title through the API
(re-running after an edit works); shell + `gh` only. Caller: `if: github.event_name ==
'pull_request'`, permissions `contents: read`, `pull-requests: read`. Input `types` overrides the
list.

## `docker-integration.yml`

Runs `make test-docker LANGS=<lang>` from the repository root (the real service, the bootstrap
container and the `test-<lang>` consumer image). On failure it uploads `compose-logs-<lang>`:
the root Makefile writes `docker compose logs` into `$COMPOSE_LOGS_DIR` before its `down -v`, and
the workflow adds the logs of any container still present.

| Input | Default |
| - | - |
| `lang` | required: `typescript`, `rust`, `go`, `python` or `java` |
| `working-directory` | `.` |
| `timeout-minutes` | 45 |
| `runs-on`, `source-artifact` | as above |

Docker Hub login (optional): with the secrets `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN` (both
`required: false`; a read-only Docker Hub access token is enough) the job runs
`docker/login-action` (pinned by SHA) before the suite, so image pulls do not hit the anonymous
rate limit. The step has `if: env.DOCKERHUB_USERNAME != ''` (and a token check), so without the
secrets it is skipped and the run pulls anonymously. The generated `ci.yml` passes them with
`secrets: inherit` on the `docker` job; set them once as organization secrets of
`grow-codes-packages` (an org admin does this; the values never appear in logs).

Pull retries: before the suite the job pulls the service images (`docker compose pull
--ignore-buildable` for the language profile) and the plain `FROM` images of
`docker/Dockerfile.<lang>`, up to 4 attempts with a growing pause (20 s, 40 s, 60 s). This also
covers registries the Docker Hub login does not, such as AWS ECR Public (`public.ecr.aws`, whose
anonymous limit answers `toomanyrequests: Rate exceeded`). When every attempt fails the step only
warns; `make test-docker` then pulls once more and fails with the registry's message.

## `wiki-sync.yml`

Publishes the repository documentation to its GitHub wiki with the generated script
`.github/scripts/wiki-sync.py` (Python standard library only) of the calling repository. The
generated `wiki.yml` calls it on pushes to `main` that touch `docs/**`, `README.md`, `mkdocs.yml`
or the script, and on `workflow_dispatch`.

| Repository | Wiki |
| - | - |
| `docs/index.md` (else `README.md`) | `Home` |
| `docs/<name>.md`, `docs/<dir>/<name>.md` | `<Title-Case-Name>`, `<Dir>-<Name>` (`docker-testing.md` → `Docker-Testing`; `<dir>/index.md` → `<Dir>`) |
| relative links to those files (anchors kept) | wiki page links; other repository files → `github.com/<repo>/blob/<branch>/…` (images: `raw`) |
| `nav` of `mkdocs.yml` | `_Sidebar.md` (sections in bold; every page when there is no nav) |
| MkDocs content tabs / admonitions / `::: module` | bold tab titles / GitHub alerts (`> [!NOTE]`) / a link to the documentation site |
| — | `_Footer.md`: where to edit the pages, link to the documentation site |

- It pushes only when a page changed (commit `docs: sync from <repo>@<sha>` by
  `github-actions[bot]`), and retries a push that lost a race.
- **It never changes or removes a page it did not write.** The pages it wrote are listed in the
  wiki file `_sdk-kit-pages.txt`; only those are updated, and only those are removed when their
  source file is gone. A hand-made page with the name of a generated page is left alone and
  reported (input `take-over: true` replaces it); the placeholder page GitHub creates when the wiki
  is enabled is replaced, and so is a page whose text already equals the generated text (ignoring
  line endings and trailing spaces), because claiming it loses nothing.
- The generated `wiki.yml` offers the same `take-over` input on a manual run (Actions → wiki → Run
  workflow); push runs never take over. Back up the wiki first (`git clone --mirror
  https://github.com/<repo>.wiki.git`); its history also keeps the replaced text.
- Authentication: `GITHUB_TOKEN` (`contents: write`) as user `x-access-token`, passed as an HTTP
  header through the git environment, so the token is never in a URL, an argument list or a file.
- The wiki must be enabled and have one page (created once in the GitHub UI); otherwise, or when
  the script is missing (run `sdk-kit sync`), the job ends green with a notice.
- Preview locally: `python3 .github/scripts/wiki-sync.py --repo <owner>/<name> --out build/wiki`
  (or `--dry-run` against the real wiki).

| Input | Default |
| - | - |
| `docs-dir` | `docs` |
| `take-over` | `false` |
| `dry-run` | `false` |
| `runs-on` | `ubuntu-24.04` |

Caller permissions: `contents: write`.

## `sdk-kit-check.yml`

Checks out sdk-kit at `sdk-kit-ref` (default `main`; the generated `ci.yml` passes `v0`) outside the repository tree, runs
`sdk-kit check --dest .` and reports `sdk-kit sync --dry-run` drift as a notice.

## `docs.yml`

1. Builds the MkDocs Material site from the root `mkdocs.yml` (tools pinned in
   `docs/requirements.txt`; Python API via mkdocstrings).
2. Builds TypeDoc (`api/typescript/`), rustdoc (`api/rust/`) and Javadoc (`api/java/`) with
   `make -C <lang> docs` and copies them into the site. Go links to pkg.go.dev.
3. Writes shields.io endpoint badges `badges/coverage-<lang>.json` from the `coverage-<lang>`
   artifacts of the run — or of the latest successful `coverage-workflow` run on the default
   branch when the run has none. Missing data shows `unknown`.
4. With `deploy: true`, deploys with `actions/deploy-pages`. If GitHub Pages is not set to
   "GitHub Actions" yet, the deploy job ends green with a notice.

| Input | Default |
| - | - |
| `deploy` | `false` |
| `api-reference` | `true` |
| `coverage-workflow` | `ci.yml` |

Caller permissions: `contents: read`, `actions: read`, `pages: write`, `id-token: write`.

## `release-packages.yml`

release-please (manifest mode; packages `typescript`, `rust`, `go`, `python`, `java`) keeps one
release PR. When it is merged, each released package is published:

| Package | Publish | Enabled when |
| - | - | - |
| npm | `npm publish --provenance --access public` (trusted publishing via OIDC) | input `npm-trusted-publishing` or secret `NPM_TOKEN` |
| crates.io | `rust-lang/crates-io-auth-action` + `cargo publish` | input `crates-trusted-publishing` or secret `CARGO_REGISTRY_TOKEN` |
| Go | ensures the `go/vX.Y.Z` tag, then `GOPROXY=https://proxy.golang.org go list -m <module>@vX.Y.Z` | always (no credentials) |
| Maven Central | `mvn -P release verify` (maven-gpg-plugin in the `release` profile of `java/pom.xml`), then the workflow zips the signed files into a Central bundle and uploads it to the Central Portal API (`publishingType=AUTOMATIC`, waits for `PUBLISHED`) | secrets `MAVEN_CENTRAL_USERNAME`, `MAVEN_CENTRAL_PASSWORD`, `MAVEN_GPG_PRIVATE_KEY` (+ `MAVEN_GPG_PASSPHRASE`) |
| PyPI | reusable job `python-build` uploads `python-dist`; the **caller's** `pypi` job uploads it with `pypa/gh-action-pypi-publish` | repository variable `PYPI_TRUSTED_PUBLISHING=true` |

Releasable means: the PR titles were Conventional Commits, `release-please-config.json` has the
five packages with `extra-files` for the version constants (Java: release-type `java`,
`skip-snapshot`, `pom.xml` and `integration/pom.xml`, whose `sdk.version` line carries the
`x-release-please-version` marker so `make -C java integration` and the Docker suite test the
released version), `.release-please-manifest.json` lists all five (`0.0.0` before the
first release) and `make release-check` passes (`sdk-kit-check.yml` runs `make release-config`).

A publish job whose credentials or trust are missing ends green with a notice, so CI stays green
until the registries are set up. PyPI trusted publishing does not accept reusable workflows,
which is why the PyPI upload lives in each repository's own `release.yml` (job `pypi`, environment
`pypi`, `id-token: write`).

Outputs: `releases-created`, `paths-released`, `<lang>-version`, `python-release-created`.

### Registry setup checklist (per repository)

| Registry | Trusted publisher settings | Then |
| - | - | - |
| npm | repository `grow-codes-packages/<key>`, workflow `release.yml` | variable `NPM_TRUSTED_PUBLISHING=true` |
| crates.io | repository `grow-codes-packages/<key>`, workflow `release.yml` | variable `CRATES_TRUSTED_PUBLISHING=true` |
| PyPI | repository `grow-codes-packages/<key>`, workflow `release.yml`, environment `pypi` | variable `PYPI_TRUSTED_PUBLISHING=true` |
| Maven Central | namespace `codes.grow.packages` verified, user token, GPG key published | the four `MAVEN_*` secrets |
| GitHub Pages | Settings → Pages → Source: GitHub Actions | — |

The variables can be set once at organization level. Repository settings: squash merge commit
title = **pull request title** (`squash_merge_commit_title=PR_TITLE`; the default
`COMMIT_OR_PR_TITLE` uses the commit message of single-commit PRs). npm provenance and the Go
proxy need **public** repositories.

## sdk-kit's own workflows

| Workflow | Jobs |
| - | - |
| `ci.yml` | PR title check; generator `make lint test check-all` (Python 3.10, 3.13); render `demo`; the five language pipelines, Docker integration per language, `sdk-kit check` and the docs build on the rendered demo (via the local reusable workflows); actionlint; sdk-kit's own docs (deployed from `main`) |
| `release.yml` | release-please (tags `vX.Y.Z`, first `v0.1.0`) and the moving major tag `v0` |
