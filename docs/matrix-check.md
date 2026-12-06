# Matrix check

`scripts/matrix-check` verifies every published Grow Codes SDK package, one row per service key
(from `spec/services.json`) and language, against the live public services: CI on `main`,
coverage, GitHub releases, the public registries, an install in a fresh container, the docs site,
README badges and sections, required repository files and package metadata. Use it before and
after every release of the service SDKs.

```sh
make matrix-check                                   # every key x language, version auto
make matrix-check ARGS="--keys jaeger --skip-install"
scripts/matrix-check --version 1.0.0 --install-jobs 2
scripts/matrix-check --keys "openbao grafana-loki" --langs "python java" --out build/mc
```

It needs Python 3.10 or newer (standard library only), the authenticated
[`gh`](https://cli.github.com/) CLI for the GitHub API, and Docker for the install check.

## Options

| Option | Default | Meaning |
| - | - | - |
| `--keys "k1 k2"` | every key in `spec/services.json` | service keys, space or comma separated |
| `--langs "..."` | `typescript rust go python java` | languages; rows keep this order |
| `--version VER\|auto` | `auto` | `auto` = per language the version in the repository's `.release-please-manifest.json` on `main`; otherwise the same version for every row |
| `--out DIR` | `build/matrix-check/<UTC yyyymmddTHHMMSSZ>/` | output directory |
| `--skip-install` | off | do not run installs; `install` becomes `skip` (counts as not passing) |
| `--deep` | off | installs also compile: `cargo check`, `go build` of a blank import, `pip check` |
| `--jobs N` | `8` | parallel rows for the network checks (HTTP and `gh api`) |
| `--install-jobs N` | `2` | parallel Docker installs, 1 to 4 |
| `--quiet` | off | no progress lines on stderr |

Exit code: `0` when every selected row passes every check, `1` when any row does not, `2` on a
usage error (unknown key or language, bad version, out-of-range job counts).

## Checks

Each row (key, language) gets these checks:

| Check | Passes when |
| - | - |
| `ci_main` | the latest completed `ci.yml` run on `main` concluded `success` and all its jobs for the language (names starting `<lang> /`) succeeded |
| `coverage` | the docs-site badge `https://grow-codes-packages.github.io/<key>/badges/coverage-<lang>.json` shows every required metric at 90 % or more: lines and branches (TypeScript, Python, Java), statements (Go), lines and regions (Rust). Metrics the badge does not show (Rust regions) come from `summary.json` of the `coverage-<lang>` artifact of that CI run |
| `docker_integration` | the job `docker (<lang>) / docker (<lang>)` of that run succeeded |
| `github_release` | a published (not draft) GitHub release exists for the tag `typescript-v<ver>`, `rust-v<ver>`, `go/v<ver>`, `python-v<ver>` or `java-v<ver>` |
| `registry` | the version is listed (and not yanked) by the registry: npm `@grow-codes/<key>`, crates.io `grow-<key>`, the Go proxy for `github.com/grow-codes-packages/<key>/go`, PyPI `grow-<key>`, Maven Central `codes.grow.packages:<key>` |
| `install` | the install below exits 0 in a fresh `docker run --rm` container |
| `pages` | `https://grow-codes-packages.github.io/<key>/` answers 200 |
| `badges` | every image in `README.md` (common badges plus the language's row of the package table, also images nested in links, reference images and `<img>`) answers 2xx with an image or JSON content type, and no shields.io badge says "not found", "invalid" or "inaccessible"; relative images must exist in the repository. shields.io keeps a "package or version not found" badge cached for hours after a first publish, so a shields.io badge that fails this way is fetched once more with a cache-busting query (`matrix_check_fresh=<run time>`); when that answer is fine the check passes and the detail lists the badge as `stale` (the plain URL clears on its own) |
| `readme_sections` | `README.md` has every `## ` heading of `template/common/README.md` |
| `repo_files` | `LICENSE`, `NOTICE`, `AGENTS.md` and `skills/<name>/SKILL.md` (every skill folder, at least one) exist on `main` |
| `author` | the package metadata names `Grow Codes <opensource@grow.codes>`: `package.json` `author`, `Cargo.toml` `authors`, `pyproject.toml` `authors`, `pom.xml` `<developers>` (with `<organization>`). Go modules have no author field, so the check reads `go/NOTICE`, `go/LICENSE`, then the root `NOTICE`/`LICENSE`, and the detail says `n/a-go` |

Installs (`<ver>` is the row version):

| Language | Image | Command |
| - | - | - |
| TypeScript | `node:24-bookworm-slim` | `npm init -y && npm install @grow-codes/<key>@<ver>`, then `import('@grow-codes/<key>')` |
| Rust | `rust:1.99-bookworm` | `cargo new x && cargo add grow-<key>@=<ver> && cargo fetch` (`--deep`: `cargo check`) |
| Go | `golang:1.26-bookworm` | `go mod init x && GOPROXY=https://proxy.golang.org go get github.com/grow-codes-packages/<key>/go@v<ver>` (`--deep`: `go build`) |
| Python | `python:3.13-slim-bookworm` | `pip install "grow-<key>==<ver>"`, then `import grow_<key_snake>` (`--deep`: `pip check`) |
| Java | `maven:3.10-eclipse-temurin-21` | `mvn -B -q dependency:get -Dartifact=codes.grow.packages:<key>:<ver>` |

Each install runs under one of the shared Docker locks `~/grow/.artifcats/locks/sdk-docker-<1..4>.lock`
(the same loop as the generated root `Makefile`: try each lock, then wait on a random one; no lock
when the directory does not exist), with `--cpus 2`, `CARGO_BUILD_JOBS=4` and `GOFLAGS=-p=4`, a
15-minute timeout (30 with `--deep`), and up to three tries when Docker itself fails (exit 125,
usually an image pull). The full output goes to `logs/install-<key>-<lang>.log`.

HTTP requests send the User-Agent `grow-sdk-matrix-check (opensource@grow.codes)` (crates.io
requires one) and are tried three times with exponential backoff on network errors, 429 and 5xx;
`gh api` calls are retried the same way. Each answer is fetched once per run (repository data is
shared by the five rows of a key); nothing is cached between runs.

## Output

`--out` (default `build/matrix-check/<stamp>/`) receives:

- `matrix.json`:

    ```json
    {
      "generatedAt": "2026-12-06T12:00:00Z",
      "sdkKitCommit": "<sha of this checkout>",
      "rows": [
        {
          "key": "jaeger",
          "lang": "python",
          "version": "0.2.0",
          "checks": {"registry": {"status": "fail", "detail": "not on PyPI (HTTP 404: ...)"}},
          "pass": false
        }
      ],
      "summary": {"packages": 85, "passed": 84}
    }
    ```

    Every row has all eleven checks; `status` is `pass`, `fail` or `skip`. The `registry` detail
    lists every version the registry has, so the file doubles as a registry snapshot.

- `matrix.md`: a table (rows key x language, one column per check, cells `ok` / `FAIL` / `skip`),
  the line `**M/N packages pass every check**` and a **Failures** list with the detail of every
  failed check. The same Markdown is printed to stdout; progress lines go to stderr.
- `logs/install-<key>-<lang>.log`: the install command and its output.

## Notes

- A row whose version cannot be resolved (`--version auto` without a manifest entry) fails its
  version-dependent checks (`github_release`, `registry`, `install`) with the reason.
- `--version auto` reads each repository's manifest on `main`, so right after a release PR merges it
  checks the new version; pass `--version` to check an older release explicitly.
- The script lives at `scripts/matrix_check.py`; its offline unit tests are
  `tests/test_matrix_check.py` (network and Docker are injected, so they run in `make test`).
