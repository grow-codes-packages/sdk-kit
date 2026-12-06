# Cross-service scenario

Six published Grow SDK packages working together, in each of the five languages, against real
servers: config from **OpenBao**, traces through the **OpenTelemetry Collector** to **Jaeger** and
**Grafana Tempo**, logs to **OpenObserve** and **Grafana Loki**, then everything read back and the
log records checked against the trace id. Full documentation: `docs/cross-service.md`.

```sh
make scenario                                # = scenarios/cross-service/run.sh, all languages at 0.2.0
scenarios/cross-service/run.sh --version 1.0.0 --langs "go python"
scenarios/cross-service/run.sh --infra-only  # the stack alone, curl instead of the SDKs
scenarios/cross-service/run.sh --help
```

Results go to `build/cross-service/<UTC stamp>/` (or `--out DIR`): `results.md` (table language x
check, also printed), `results.json`, `logs/`, and `compose.log` when something failed. Exit
status 0 = every language passed, 1 = a failure, 2 = usage error.

| Path | What |
| - | - |
| `run.sh` | the runner: one sdk-docker lock, project `xsvc-<rand8>`, stack up + bootstrap, `run --rm --build app-<lang>` per language, results, always `down -v --remove-orphans` |
| `compose.yml` | the stack (images pinned to `spec/services.json`), `bootstrap`, `infra-check` and `app-<lang>` (profile `<lang>`); no host ports |
| `config/` | `loki.yaml`, `tempo.yaml` (from the service fixtures) and `otel-collector.yaml` (traces to Jaeger and Tempo) |
| `bootstrap/bootstrap.sh` | seeds OpenBao `secret/cross-service/config`, checks the OpenObserve login, writes `/bootstrap/env` |
| `bootstrap/infra-check.sh` | the SDK-free round trip used by `--infra-only` |
| `apps/<lang>/` | one app per language; installs the six packages from the public registries and prints one `SCENARIO_RESULT {json}` line |

All credentials are test-only and generated per run; nothing is published on host ports.
