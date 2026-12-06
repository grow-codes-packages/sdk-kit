#!/usr/bin/env bash
# Cross-service scenario runner (GRO-1385): one stack, every language app in turn.
#
# usage: scenarios/cross-service/run.sh [options]
#   --version VER|auto  package version the apps install (build arg SDK_VERSION, default 0.2.0).
#                       auto = per language, each of the six packages at the version in that
#                       repository's .release-please-manifest.json on main (gh api)
#   --langs "L ..."     languages to run, in order (default "typescript rust go python java")
#   --out DIR           output directory (default build/cross-service/<UTC yyyymmddTHHMMSSZ>)
#   --keep-logs         always save compose.log (default: only when something failed)
#   --infra-only        skip the apps; run the SDK-free `infra-check` round trip instead
#   --timeout SECONDS   limit for each app build + run (default 1800; needs timeout(1))
#   -h, --help          show this help
#
# What it does: takes one sdk-docker lock (~/grow/.artifcats/locks/sdk-docker-<1..4>.lock when that
# directory exists; first free one, else waits on a random one), starts the stack as compose project
# xsvc-<rand8> with fresh test-only credentials, waits for every health check and for bootstrap, then
# per language `docker compose run --rm --build app-<lang>` with a new SCENARIO_RUN_ID (12 hex) and
# collects its single `SCENARIO_RESULT {json}` stdout line. Writes <out>/results.json (one object
# per language: the app result + exitCode, durationS, log), <out>/results.md (also printed), the
# per-language logs in <out>/logs/, and <out>/compose.log (credentials redacted) when anything
# failed. The stack is always removed with `down -v --remove-orphans`.
# Exit status: 0 = every language ok, 1 = any failure, 2 = usage error.
set -eu
set -o pipefail

here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../.." && pwd)
ALL_LANGS="typescript rust go python java"
# the six packages every app installs (build arg <KEY>_VERSION overrides SDK_VERSION per package)
SCENARIO_KEYS="openbao openobserve grafana-loki opentelemetry-collector jaeger grafana-tempo"
STACK_SERVICES="openbao openobserve loki tempo jaeger otel-collector"

usage() {
	sed -n '4,15p' "$0" | sed 's/^# \{0,1\}//'
}
usage_error() {
	printf 'run.sh: %s\n' "$*" >&2
	usage >&2
	exit 2
}
say() { printf '==> %s\n' "$*" >&2; }
rand_hex() { od -An -N"$1" -tx1 /dev/urandom | tr -d ' \n'; }
override_var() { # grafana-loki -> GRAFANA_LOKI_VERSION
	printf '%s_VERSION' "$(printf '%s' "$1" | tr '[:lower:]-' '[:upper:]_')"
}

version=0.2.0
langs=$ALL_LANGS
out=""
keep_logs=0
infra_only=0
run_timeout=1800
while [ $# -gt 0 ]; do
	case $1 in
	--version | --langs | --out | --timeout)
		[ $# -ge 2 ] || usage_error "$1 needs a value"
		case $1 in
		--version) version=$2 ;;
		--langs) langs=$2 ;;
		--out) out=$2 ;;
		--timeout) run_timeout=$2 ;;
		esac
		shift 2
		;;
	--version=*) version=${1#*=}; shift ;;
	--langs=*) langs=${1#*=}; shift ;;
	--out=*) out=${1#*=}; shift ;;
	--timeout=*) run_timeout=${1#*=}; shift ;;
	--keep-logs) keep_logs=1; shift ;;
	--infra-only) infra_only=1; shift ;;
	-h | --help) usage; exit 0 ;;
	*) usage_error "unknown argument '$1'" ;;
	esac
done

# shellcheck disable=SC2086 # word splitting of the language list is intended
set -- $langs
[ $# -gt 0 ] || usage_error "--langs is empty"
for lang in "$@"; do
	case " $ALL_LANGS " in *" $lang "*) ;; *) usage_error "unknown language '$lang' (expected: $ALL_LANGS)" ;; esac
done
langs="$*"
if [ "$version" != auto ] && ! printf '%s' "$version" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+([-+][0-9A-Za-z.+-]+)?$'; then
	usage_error "invalid --version '$version' (expected X.Y.Z or auto)"
fi
case $run_timeout in '' | *[!0-9]*) usage_error "invalid --timeout '$run_timeout'" ;; esac
[ "$infra_only" -eq 0 ] || langs=infra

for tool in docker python3 od; do
	command -v "$tool" >/dev/null 2>&1 || { printf 'run.sh: %s is required\n' "$tool" >&2; exit 2; }
done
if [ "$version" = auto ] && [ "$infra_only" -eq 0 ]; then
	command -v gh >/dev/null 2>&1 || { printf 'run.sh: --version auto needs the gh CLI\n' >&2; exit 2; }
fi
tmo=()
if [ "$run_timeout" -gt 0 ] && command -v timeout >/dev/null 2>&1; then
	tmo=(timeout -k 20 "$run_timeout")
fi

[ -n "$out" ] || out="$root/build/cross-service/$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$out/logs"
out=$(cd "$out" && pwd)
summary="$out/.runs.tsv"
: >"$summary"

# --- versions -------------------------------------------------------------------------------------
# resolve_versions LANG -> exports SDK_VERSION and the six *_VERSION overrides for that language
resolve_versions() {
	local lang=$1 key var v
	if [ "$version" != auto ]; then
		export SDK_VERSION="$version"
		for key in $SCENARIO_KEYS; do export "$(override_var "$key")="; done
		return 0
	fi
	for key in $SCENARIO_KEYS; do
		if [ ! -s "$out/manifests/$key.json" ]; then
			mkdir -p "$out/manifests"
			gh api -H 'Accept: application/vnd.github.raw' \
				"repos/grow-codes-packages/$key/contents/.release-please-manifest.json" >"$out/manifests/$key.json"
		fi
		v=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))[sys.argv[2]])' "$out/manifests/$key.json" "$lang")
		var=$(override_var "$key")
		export "$var=$v"
		[ "$key" != openbao ] || export SDK_VERSION="$v"
	done
}

# --- lock (same loop as the generated root Makefile) ------------------------------------------------
lock_dir=${SDK_DOCKER_LOCK_DIR:-$HOME/grow/.artifcats/locks}
if [ -d "$lock_dir" ] && command -v flock >/dev/null 2>&1; then
	got=""
	for n in 1 2 3 4; do
		exec 9>>"$lock_dir/sdk-docker-$n.lock"
		if flock -n 9; then got=$n; break; fi
		exec 9>&-
	done
	if [ -z "$got" ]; then
		n=$(($(od -An -N1 -tu1 /dev/urandom | tr -d ' ') % 4 + 1))
		say "all Docker locks busy, waiting for sdk-docker-$n.lock"
		exec 9>>"$lock_dir/sdk-docker-$n.lock"
		flock 9
		got=$n
	fi
	say "holding $lock_dir/sdk-docker-$got.lock"
fi

# --- stack ------------------------------------------------------------------------------------------
project="xsvc-$(rand_hex 4)"
# Fresh TEST-ONLY credentials per run; exported for compose interpolation, never printed.
XSVC_OPENBAO_TOKEN="xsvc-$(rand_hex 16)"
XSVC_OPENOBSERVE_PASSWORD="Gw1-$(rand_hex 12)"
XSVC_OPENOBSERVE_EMAIL="admin@cross-service.local"
XSVC_IMAGE_TAG=local
export XSVC_OPENBAO_TOKEN XSVC_OPENOBSERVE_PASSWORD XSVC_OPENOBSERVE_EMAIL XSVC_IMAGE_TAG
compose() { docker compose -f "$here/compose.yml" -p "$project" "$@"; }

# Dev-mode OpenBao prints its (in-memory, per-run) unseal key and root token at start.
redact() {
	sed -e "s/$XSVC_OPENBAO_TOKEN/***/g" -e "s/$XSVC_OPENOBSERVE_PASSWORD/***/g" -e 's/\(Unseal Key: \).*/\1***/'
}

# shellcheck disable=SC2317,SC2329 # invoked from the EXIT trap
save_compose_log() {
	{
		compose --profile '*' ps -a 2>&1 || true
		echo
		compose --profile '*' logs --no-color --timestamps 2>&1 || true
	} | redact >"$out/compose.log" || true
	say "compose logs saved to $out/compose.log"
}

final_rc=1
cleaned=0
# shellcheck disable=SC2317,SC2329 # invoked by the EXIT trap
cleanup() {
	[ "$cleaned" -eq 0 ] || return 0
	cleaned=1
	if [ "$final_rc" -ne 0 ] || [ "$keep_logs" -eq 1 ]; then save_compose_log; fi
	say "removing project $project (down -v --remove-orphans)"
	compose --profile '*' down -v --remove-orphans --timeout 10 >/dev/null 2>&1 ||
		say "warning: 'docker compose down' failed for project $project"
}
trap cleanup EXIT
trap 'final_rc=130; exit 130' INT
trap 'final_rc=143; exit 143' TERM

stack_ok=1
stack_error=""
say "project $project: starting $STACK_SERVICES"
# shellcheck disable=SC2086 # service list
if ! compose up -d --wait --wait-timeout 300 $STACK_SERVICES >"$out/logs/stack-up.log" 2>&1; then
	stack_ok=0
	stack_error="stack services did not become healthy (see logs/stack-up.log and compose.log)"
fi
if [ "$stack_ok" -eq 1 ]; then
	say "running bootstrap"
	if compose up -d --no-deps bootstrap >>"$out/logs/stack-up.log" 2>&1; then
		cid=$(compose ps -a -q bootstrap)
		brc=$(timeout 300 docker wait "$cid" 2>/dev/null || echo 124)
		compose logs --no-color bootstrap 2>&1 | redact >"$out/logs/bootstrap.log" || true
		if [ "$brc" != 0 ]; then
			stack_ok=0
			stack_error="bootstrap exited with status $brc (see logs/bootstrap.log)"
		fi
	else
		stack_ok=0
		stack_error="bootstrap could not start (see logs/stack-up.log)"
	fi
fi
if [ "$stack_ok" -eq 1 ]; then say "stack ready"; else say "stack failed: $stack_error"; fi

# --- languages --------------------------------------------------------------------------------------
for lang in $langs; do
	run_id=$(rand_hex 6)
	export SCENARIO_RUN_ID="$run_id"
	stdout_log="logs/$lang.out"
	stderr_log="logs/$lang.log"
	: >"$out/$stdout_log"
	: >"$out/$stderr_log"
	start=$(date +%s)
	rc=0
	note=""
	if [ "$stack_ok" -ne 1 ]; then
		rc=125
		note=$stack_error
	elif [ "$lang" = infra ]; then
		say "infra-check (run $run_id)"
		${tmo[@]+"${tmo[@]}"} docker compose -f "$here/compose.yml" -p "$project" --profile infra-check \
			run --rm --no-deps -T infra-check >"$out/$stdout_log" 2>"$out/$stderr_log" || rc=$?
	elif [ ! -f "$here/apps/$lang/Dockerfile" ]; then
		rc=127
		note="scenarios/cross-service/apps/$lang/Dockerfile is missing"
	elif ! resolve_versions "$lang" 2>>"$out/$stderr_log"; then
		rc=126
		note="could not resolve --version auto for $lang (gh api failed)"
	else
		say "$lang: build + run (run $run_id, SDK_VERSION $SDK_VERSION)"
		# --no-deps: the stack is already healthy and bootstrap already ran (once).
		${tmo[@]+"${tmo[@]}"} docker compose -f "$here/compose.yml" -p "$project" --profile "$lang" \
			run --rm --build --no-deps -T "app-$lang" >"$out/$stdout_log" 2>"$out/$stderr_log" || rc=$?
	fi
	[ "$rc" -ne 124 ] || note="timed out after ${run_timeout}s"
	duration=$(($(date +%s) - start))
	printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$lang" "$run_id" "$rc" "$duration" "$stdout_log" "$stderr_log" "$note" >>"$summary"
	say "$lang: exit $rc after ${duration}s"
done

# --- results ----------------------------------------------------------------------------------------
agg_rc=0
python3 - "$out" "$summary" "$project" "$version" <<'PY' || agg_rc=$?
import json
import os
import sys

out, summary, project, version = sys.argv[1:5]
CHECKS = ["openbaoConfig", "openobserveLog", "lokiLog", "jaegerTrace", "tempoTrace", "logTraceCorrelation"]
results = []
with open(summary, encoding="utf-8") as fh:
    for raw in fh:
        lang, run_id, rc, duration, out_log, err_log, note = raw.rstrip("\n").split("\t")
        lines = []
        with open(os.path.join(out, out_log), encoding="utf-8", errors="replace") as lf:
            lines = [ln.rstrip("\r\n") for ln in lf if ln.startswith("SCENARIO_RESULT ")]
        errors = []
        result = None
        if len(lines) == 1:
            try:
                result = json.loads(lines[0][len("SCENARIO_RESULT "):])
                if not isinstance(result, dict):
                    raise ValueError("not an object")
            except ValueError as exc:
                errors.append(f"SCENARIO_RESULT line is not a JSON object: {exc}")
                result = None
        elif not lines:
            if not note:
                errors.append("no SCENARIO_RESULT line on stdout")
        else:
            errors.append(f"{len(lines)} SCENARIO_RESULT lines on stdout (expected exactly 1)")
        if result is None:
            result = {"lang": lang, "runId": run_id, "checks": {c: False for c in CHECKS}, "errors": [], "ok": False}
        result.setdefault("errors", [])
        if note:
            errors.insert(0, note)
        if int(rc) != 0 and result.get("ok") is True:
            errors.append(f"exit status {rc} although the result says ok")
        if result.get("lang") != lang:
            errors.append(f"result lang {result.get('lang')!r} != {lang!r}")
        if result.get("runId") != run_id:
            errors.append(f"result runId {result.get('runId')!r} != {run_id!r}")
        result["errors"] = [str(e) for e in result["errors"]] + errors
        result["ok"] = bool(result.get("ok") is True and int(rc) == 0 and not errors)
        result["exitCode"] = int(rc)
        result["durationS"] = int(duration)
        result["log"] = err_log
        result["stdout"] = out_log
        results.append(result)

with open(os.path.join(out, "results.json"), "w", encoding="utf-8") as fh:
    json.dump(results, fh, indent=2)
    fh.write("\n")

def cell(value):
    return "ok" if value is True else ("FAIL" if value is False else "-")

passed = sum(1 for r in results if r["ok"])
md = [
    "# Cross-service scenario results",
    "",
    f"Project `{project}`, version `{version}`.",
    "",
    "| lang | runId | " + " | ".join(CHECKS) + " | ok | exit | time |",
    "| - | - | " + " | ".join("-" for _ in CHECKS) + " | - | - | - |",
]
for r in results:
    checks = r.get("checks") if isinstance(r.get("checks"), dict) else {}
    md.append(
        f"| {r['lang']} | `{r.get('runId', '')}` | "
        + " | ".join(cell(checks.get(c)) for c in CHECKS)
        + f" | {cell(r['ok'])} | {r['exitCode']} | {r['durationS']}s |"
    )
md += ["", f"**{passed}/{len(results)} languages pass every check**", ""]
versions = [r for r in results if isinstance(r.get("versions"), dict)]
if versions:
    md += ["## Package versions", "", "| lang | " + " | ".join(versions[0]["versions"]) + " |",
           "| - | " + " | ".join("-" for _ in versions[0]["versions"]) + " |"]
    for r in versions:
        md.append(f"| {r['lang']} | " + " | ".join(str(r["versions"].get(k, "")) for k in versions[0]["versions"]) + " |")
    md.append("")
failures = [r for r in results if not r["ok"]]
if failures:
    md += ["## Failures", ""]
    for r in failures:
        detail = "; ".join(r["errors"]) or "failed without details"
        md.append(f"- **{r['lang']}** (exit {r['exitCode']}, log `{r['log']}`): {detail}")
    md.append("")
text = "\n".join(md)
with open(os.path.join(out, "results.md"), "w", encoding="utf-8") as fh:
    fh.write(text)
print(text)
sys.exit(0 if results and passed == len(results) else 1)
PY

final_rc=$agg_rc
[ "$final_rc" -le 1 ] || final_rc=1
say "results in $out (results.json, results.md)"
exit "$final_rc"
