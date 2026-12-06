# conformance-published

Runs each service repository's Docker integration + conformance suite against the **published**
packages (npm, crates.io, Go proxy, PyPI, Maven Central) instead of the repository sources.
Full documentation: [docs/conformance-published.md](../../docs/conformance-published.md).

```sh
scripts/conformance-published/run.sh --keys openbao --jobs 2          # one service, 5 languages
scripts/conformance-published/run.sh --version auto --jobs 3          # all 85 packages (2-3 h)
scripts/conformance-published/run.sh --keys openbao --dry-run         # plan only
make conformance-published ARGS="--keys openbao --langs python"
```

| File | Role |
| - | - |
| `run.sh` | resolves versions (`auto` = release-please manifest on `main` via `gh api`), shallow-clones `grow-codes-packages/<key>` at the release tag into `<out>/src/<key>-<lang>`, runs the suites in a pool of `--jobs` (1..4) under the shared `sdk-docker-<1..4>.lock`, writes `results.json`, `results.md`, `logs/` |
| `compose.published.yml` | override copied next to the clone's `docker/compose.yml`: image `grow-sdk-<key>-published-test-<lang>`, `build.dockerfile` and build args `KEY`, `KEY_SNAKE`, `PKG_VERSION` (from `GROW_CONF_KEY`, `GROW_CONF_KEY_SNAKE`, `GROW_CONF_PKG_VERSION`) |
| `Dockerfile.published.<lang>` | the template `Dockerfile.<lang>` without the local build/pack step; installs the package at `PKG_VERSION` from the public registry into `<lang>/integration` and fails the build if the registry does not serve that version |

Rules kept by the runner: unique Compose project `conf-<key>-<lang>-<rand8>`, no host ports, a trap
that always runs `docker compose down -v --remove-orphans`, at most four Docker suites at once
through the shared locks, `~/grow/open-source` checkouts never touched, nothing deleted outside its
own Compose project. Exit status `0` = all pass, `1` = any failure, `2` = usage error.
