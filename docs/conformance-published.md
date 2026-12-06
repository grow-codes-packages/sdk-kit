# Published-package conformance

`scripts/conformance-published/run.sh` runs every service repository's Docker integration and
conformance suite (SPEC §8) against the packages **as published** on the public registries, instead
of building them from the repository sources. It answers one question for each of the
17 services × 5 languages: does a user who installs the released package get something that passes
the same suite the repository's CI runs?

| Language | Installed from | Release tag cloned |
| - | - | - |
| TypeScript | npm `@grow-codes/<key>@<ver>` | `typescript-v<ver>` |
| Rust | crates.io `grow-<key> = "=<ver>"` | `rust-v<ver>` |
| Go | `proxy.golang.org` `github.com/grow-codes-packages/<key>/go@v<ver>` | `go/v<ver>` |
| Python | PyPI `grow-<key>[all]==<ver>` | `python-v<ver>` |
| Java | Maven Central `codes.grow.packages:<key>:<ver>` | `java-v<ver>` |

## Usage

```sh
make conformance-published ARGS="--keys openbao --jobs 2"
# or directly
scripts/conformance-published/run.sh --version auto --jobs 3
scripts/conformance-published/run.sh --keys "openbao grafana-loki" --langs "python go" --version 1.0.0
scripts/conformance-published/run.sh --keys openbao --dry-run     # versions + tags only
```

| Option | Default | Meaning |
| - | - | - |
| `--keys "k1 k2"` | every key of `spec/services.json` | services to test (spaces or commas) |
| `--langs "l1 l2"` | `typescript rust go python java` | languages to test |
| `--version auto\|X.Y.Z` | `auto` | `auto` = per language the version in the repository's `.release-please-manifest.json` on `main` (read with `gh api`); a fixed version applies to every language |
| `--out DIR` | `build/conformance-published/<UTC yyyymmddTHHMMSSZ>/` | output folder; must not hold an earlier run |
| `--jobs N` | `2` | runs in parallel, 1..4 |
| `--timeout S` | `3600` | limit for one run (image build + tests); `0` = none |
| `--dry-run` | | resolve versions and print the plan; no clone, no Docker |

Exit status: `0` every run passed, `1` at least one run failed, `2` usage or environment error
(missing `docker`, `gh`, `git`, `python3`, unknown language, bad version).

Requirements: Docker with Compose v2, `git`, `python3`, `timeout` (coreutils), `gh` (authenticated,
for `--version auto`) and `flock` (util-linux) for the shared Docker locks.

## What one run does

For each selected (key, language):

1. **Version.** `auto` reads `.release-please-manifest.json` of `grow-codes-packages/<key>` on
   `main` (a copy is kept in `<out>/manifests/<key>.json`).
2. **Clone.** `git clone --depth 1 --branch <tag> https://github.com/grow-codes-packages/<key>.git
   <out>/src/<key>-<lang>`: the suite, the service under test and its bootstrap are exactly the
   ones of the release. Local checkouts are never touched.
3. **Override.** `Dockerfile.published.<lang>` and `compose.published.yml` are copied into the
   clone's `docker/` folder. The override changes only the image name
   (`grow-sdk-<key>-published-test-<lang>:<ver>`) and the build (`dockerfile` and the build args
   `KEY`, `KEY_SNAKE`, `PKG_VERSION`) of the `test-<lang>` services. The service, `bootstrap`,
   environment, volumes and health checks stay the repository's own.
4. **Run** under one of the shared Docker locks
   `$SDK_DOCKER_LOCK_DIR/sdk-docker-<1..4>.lock` (default `~/grow/.artifcats/locks`; the first
   free lock, else wait for a random one, the same loop as the generated root `Makefile`):

   ```sh
   docker compose -f docker/compose.yml -f docker/compose.published.yml \
     -p conf-<key>-<lang>-<rand8> --profile <lang> run --rm --build test-<lang>
   ```

   A trap always runs `docker compose … down -v --remove-orphans` for that unique project, also on
   timeout and Ctrl-C. No host ports are published.

### The published Dockerfiles

They are the template Dockerfiles (`template/docker/Dockerfile.<lang>`) without the local
build/pack step. Only the consumer project (`<lang>/integration`) and `conformance/` are copied into
the image, so the package sources of the repository cannot leak into the test. Each image build
fails early when the registry does not serve the expected version, and prints where it came from.

| Language | Install step | Test command |
| - | - | - |
| TypeScript | `npm install --no-save @grow-codes/${KEY}@${PKG_VERSION}` in `typescript/integration`, checks the installed `package.json` version and imports the package | `npm test` |
| Python | `pip install -r requirements.txt "grow-${KEY}[all]==${PKG_VERSION}"`, checks the distribution version and imports `grow_${KEY_SNAKE}` | `python -m pytest` |
| Go | `go mod edit -dropreplace=<module> -require=<module>@v${PKG_VERSION}`, `GOFLAGS=-mod=mod go mod tidy` with `GOPROXY=https://proxy.golang.org,direct`, checks `go list -m` (no replace), `go vet`, `go test -c` | the compiled `integration.test -test.v` |
| Rust | `rust/integration` built standalone: `grow-${KEY} = { path = "..", … }` becomes `{ version = "=${PKG_VERSION}", … }` (features kept), lockfile dropped, `cargo generate-lockfile`, checks that `Cargo.lock` takes the crate from the crates.io registry, `cargo test --no-run` | `cargo test --locked --offline -- --test-threads=1` |
| Java | no `mvn install`: `mvn -Dsdk.version=${PKG_VERSION} -Dintegration.failIfNoTests=false test` in `java/integration` resolves the artifact from Maven Central (the build checks `_remote.repositories`) | `mvn -o -Dsdk.version=${PKG_VERSION} test` |

`KEY_SNAKE` comes from `keySnake` in `spec/services.json` (for a key not in the catalog, `-` becomes
`_`).

## Output

```text
<out>/
  results.json            {"generatedAt","sdkKitCommit","version","rows":[…],"summary":{"runs","passed"}}
  results.md              table key × language, "**M/N runs pass**", failures with log paths
  tasks.tsv               the plan: key, lang, version, tag, error
  manifests/<key>.json    release-please manifests read for --version auto
  logs/<key>-<lang>.log   clone + image build + test output of one run
  logs/<key>-<lang>.compose.log   docker compose logs of a failed run (service, bootstrap, …)
  rows/<key>-<lang>.json  one row per run (results.json is built from these)
  src/<key>-<lang>/       the shallow clone at the release tag
```

A row of `results.json`:

```json
{"key": "openbao", "lang": "python", "version": "0.2.0", "tag": "python-v0.2.0",
 "status": "pass", "durationS": 212, "log": "logs/openbao-python.log", "detail": "ok"}
```

`detail` says why a run failed: release tag not found, clone failed, `docker compose config`
failed, image build failed (package not installable or tests do not compile), test suite failed,
timed out, or interrupted. `results.md` is also printed at the end.

## Cost and cleanup

A full run is 85 image builds plus 85 service stacks, roughly 2–3 hours at `--jobs 3` on the shared
dev server; run it with `nice -n 10` and keep the total of Docker suites (including other tools) at
four. Test images are tagged `grow-sdk-<key>-published-test-<lang>:<version>`, so a rerun of the same
version replaces the tag instead of adding new images; the runner never removes images, clones or
earlier output folders. Remove them by hand when they are no longer needed.

## Relation to the other GRO-1385 tools

- `scripts/matrix-check` checks the release state of every package (CI, coverage, registries,
  fresh-container install, Pages, README); see [Matrix check](matrix-check.md).
- `scenarios/cross-service/` runs one app per language that uses six published packages together;
  see [Cross-service scenario](cross-service.md).
- This runner is the deepest check: the full per-service suite against each published package.
