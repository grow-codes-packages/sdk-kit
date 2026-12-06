#!/usr/bin/env bash
# sdk-kit scripts/conformance-published/run.sh (GRO-1385)
#
# Run every selected service repository's Docker integration + conformance suite against the
# PUBLISHED packages (npm, crates.io, Go proxy, PyPI, Maven Central) instead of the repository
# sources.
#
# usage: scripts/conformance-published/run.sh [options]
#   --keys "k1 k2"     service keys (default: every key in spec/services.json)
#   --langs "l1 l2"    languages (default: "typescript rust go python java")
#   --version V        auto (default; per language the version in the repository's
#                      .release-please-manifest.json on main, read with gh api) or X.Y.Z
#   --out DIR          output folder (default: build/conformance-published/<UTC stamp>)
#   --jobs N           parallel runs, 1..4 (default 2); each Docker run also holds one of
#                      $SDK_DOCKER_LOCK_DIR/sdk-docker-<1..4>.lock
#   --timeout S        stop one run (build + tests) after S seconds, 0 = no limit (default 3600)
#   --dry-run          resolve versions and print the plan; no clone, no Docker
#   -h, --help         this help
#
# Per (key, lang): shallow-clone github.com/grow-codes-packages/<key> at the release tag into
# <out>/src/<key>-<lang>, copy Dockerfile.published.<lang> + compose.published.yml into its
# docker/ folder, then
#   docker compose -f docker/compose.yml -f docker/compose.published.yml \
#     -p conf-<key>-<lang>-<rand8> --profile <lang> run --rm --build test-<lang>
# and always `down -v --remove-orphans`. Writes <out>/results.json, <out>/results.md and
# <out>/logs/<key>-<lang>.log (+ <key>-<lang>.compose.log for a failed run).
# Exit status: 0 = every run passed, 1 = any run failed, 2 = usage or environment error.
set -eu
set -o pipefail

ALL_LANGS="typescript rust go python java"
ORG="grow-codes-packages"
HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$HERE/../.." && pwd)
SERVICES_JSON="$ROOT/spec/services.json"
LOCK_DIR=${SDK_DOCKER_LOCK_DIR:-$HOME/grow/.artifcats/locks}
LOCK_COUNT=4

say() { printf 'conformance-published: %s\n' "$*" >&2; }
die_usage() {
	say "$*"
	say "run with --help for usage"
	exit 2
}
usage() {
	sed -n '8,19p' "$0" | sed 's/^# \{0,1\}//'
	exit "${1:-0}"
}
is_uint() { case $1 in '' | *[!0-9]*) return 1 ;; esac; }
words() { printf '%s' "$1" | tr ',' ' '; }

# ---------------------------------------------------------------------------------------- options
keys=""
langs=""
version="auto"
out=""
jobs=2
run_timeout=3600
dry_run=0
need_arg() {
	if [ "$#" -lt 2 ] || [ -z "$2" ]; then die_usage "option $1 needs a value"; fi
}
while [ "$#" -gt 0 ]; do
	case $1 in
	--keys) need_arg "$@"; keys=$(words "$2"); shift 2 ;;
	--keys=*) keys=$(words "${1#*=}"); shift ;;
	--langs) need_arg "$@"; langs=$(words "$2"); shift 2 ;;
	--langs=*) langs=$(words "${1#*=}"); shift ;;
	--version) need_arg "$@"; version=$2; shift 2 ;;
	--version=*) version=${1#*=}; shift ;;
	--out) need_arg "$@"; out=$2; shift 2 ;;
	--out=*) out=${1#*=}; shift ;;
	--jobs) need_arg "$@"; jobs=$2; shift 2 ;;
	--jobs=*) jobs=${1#*=}; shift ;;
	--timeout) need_arg "$@"; run_timeout=$2; shift 2 ;;
	--timeout=*) run_timeout=${1#*=}; shift ;;
	--dry-run) dry_run=1; shift ;;
	-h | --help) usage 0 ;;
	*) die_usage "unknown argument: $1" ;;
	esac
done

if ! is_uint "$jobs" || [ "$jobs" -lt 1 ] || [ "$jobs" -gt "$LOCK_COUNT" ]; then
	die_usage "--jobs must be 1..$LOCK_COUNT (got '$jobs')"
fi
is_uint "$run_timeout" || die_usage "--timeout must be a number of seconds (got '$run_timeout')"
case $version in
auto) ;;
*)
	printf '%s' "$version" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+([-+][0-9A-Za-z.+-]+)?$' ||
		die_usage "--version must be auto or X.Y.Z (got '$version')"
	;;
esac

for tool in python3 git; do
	command -v "$tool" >/dev/null 2>&1 || die_usage "$tool is required"
done
[ -f "$SERVICES_JSON" ] || die_usage "missing $SERVICES_JSON"

# key -> keySnake from spec/services.json (unknown keys, e.g. later additions: '-' -> '_').
declare -A SNAKE=()
while read -r k s; do
	SNAKE[$k]=$s
done < <(python3 -c 'import json,sys
for s in json.load(open(sys.argv[1])):
    print(s["key"], s.get("keySnake") or s["key"].replace("-", "_"))' "$SERVICES_JSON")

if [ -z "$(printf '%s' "$keys" | tr -d ' ')" ]; then
	# Default: every key, in services.json order.
	keys=$(python3 -c 'import json,sys; print(" ".join(s["key"] for s in json.load(open(sys.argv[1]))))' "$SERVICES_JSON")
fi
[ -n "$keys" ] || die_usage "no keys selected"
for k in $keys; do
	printf '%s' "$k" | grep -Eq '^[a-z0-9][a-z0-9-]*$' || die_usage "invalid key '$k'"
	if [ -z "${SNAKE[$k]:-}" ]; then
		say "warning: '$k' is not in spec/services.json; keySnake = ${k//-/_}"
		SNAKE[$k]=${k//-/_}
	fi
done
[ -n "$langs" ] || langs=$ALL_LANGS
for l in $langs; do
	case " $ALL_LANGS " in *" $l "*) ;; *) die_usage "unknown language '$l' (expected: $ALL_LANGS)" ;; esac
done

if [ "$dry_run" -eq 0 ]; then
	for tool in docker timeout; do
		command -v "$tool" >/dev/null 2>&1 || die_usage "$tool is required"
	done
	docker compose version >/dev/null 2>&1 || die_usage "docker compose (v2) is required"
fi
if [ "$version" = auto ]; then
	command -v gh >/dev/null 2>&1 || die_usage "gh is required for --version auto"
fi

[ -n "$out" ] || out="$ROOT/build/conformance-published/$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$out"
out=$(cd "$out" && pwd)
if [ -e "$out/results.json" ] || [ -e "$out/src" ]; then
	die_usage "$out already holds a run; pick a new --out (nothing is overwritten)"
fi
mkdir -p "$out/logs" "$out/rows" "$out/manifests"

tag_for() { # lang version -> release tag
	case $1 in
	go) printf 'go/v%s' "$2" ;;
	*) printf '%s-v%s' "$1" "$2" ;;
	esac
}

rand8() {
	local r
	r=$(LC_ALL=C tr -dc 'a-z0-9' </dev/urandom 2>/dev/null | head -c 8) || true
	[ "${#r}" -eq 8 ] || r=$(printf '%04x%04x' "$RANDOM" "$RANDOM")
	printf '%s' "$r"
}

# ------------------------------------------------------------------------------ version resolution
# auto: .release-please-manifest.json on main of each repository, saved to <out>/manifests/.
declare -A MANIFEST_OK=()
fetch_manifest() {
	local key=$1 dest="$out/manifests/$1.json" try
	for try in 1 2 3; do
		if gh api -H 'Accept: application/vnd.github.raw+json' \
			"repos/$ORG/$key/contents/.release-please-manifest.json?ref=main" >"$dest.tmp" 2>>"$out/manifests/errors.log" &&
			python3 -c 'import json,sys; json.load(open(sys.argv[1]))' "$dest.tmp" 2>/dev/null; then
			mv "$dest.tmp" "$dest"
			return 0
		fi
		sleep $((try * 2))
	done
	mv "$dest.tmp" "$dest.invalid" 2>/dev/null || true
	return 1
}
manifest_version() { # key lang
	python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get(sys.argv[2], ""))' \
		"$out/manifests/$1.json" "$2"
}

tasks="$out/tasks.tsv" # key lang version tag error
: >"$tasks"
for k in $keys; do
	if [ "$version" = auto ]; then
		if fetch_manifest "$k"; then MANIFEST_OK[$k]=1; else MANIFEST_OK[$k]=0; fi
	fi
	for l in $langs; do
		v=$version err=""
		if [ "$version" = auto ]; then
			v=""
			if [ "${MANIFEST_OK[$k]}" = 1 ]; then
				v=$(manifest_version "$k" "$l")
				[ -n "$v" ] || err="no '$l' entry in .release-please-manifest.json on main"
			else
				err="could not read .release-please-manifest.json of $ORG/$k (gh api)"
			fi
		fi
		t=""
		[ -z "$v" ] || t=$(tag_for "$l" "$v")
		printf '%s\t%s\t%s\t%s\t%s\n' "$k" "$l" "${v:--}" "${t:--}" "${err:--}" >>"$tasks"
	done
done

total=$(wc -l <"$tasks" | tr -d ' ')
say "$total run(s), jobs=$jobs, output $out"
if [ "$dry_run" -eq 1 ]; then
	printf 'key\tlang\tversion\ttag\terror\n'
	cat "$tasks"
	exit 0
fi

# ----------------------------------------------------------------------------------- one run
# write_row key lang version tag status duration detail
write_row() {
	python3 - "$out/rows/$1-$2.json" "$@" <<'PY'
import json, sys
path, key, lang, version, tag, status, duration, detail = sys.argv[1:9]
row = {
    "key": key,
    "lang": lang,
    "version": None if version == "-" else version,
    "tag": None if tag == "-" else tag,
    "status": status,
    "durationS": int(duration),
    "log": f"logs/{key}-{lang}.log",
    "detail": detail,
}
with open(path, "w", encoding="utf-8") as fh:
    json.dump(row, fh)
PY
}

# Take the first free sdk-docker lock (fd 9), else wait for a random one, like the generated root
# Makefile's test-docker loop. No lock folder or no flock(1): run unlocked.
acquire_docker_lock() {
	local n
	if [ ! -d "$LOCK_DIR" ] || ! command -v flock >/dev/null 2>&1; then
		echo "==> no $LOCK_DIR or flock(1): running without a Docker lock"
		return 0
	fi
	for n in $(seq 1 "$LOCK_COUNT"); do
		exec 9>>"$LOCK_DIR/sdk-docker-$n.lock"
		if flock -n 9; then
			echo "==> holding sdk-docker-$n.lock"
			return 0
		fi
		exec 9>&-
	done
	n=$((RANDOM % LOCK_COUNT + 1))
	echo "==> all Docker locks busy, waiting for sdk-docker-$n.lock"
	exec 9>>"$LOCK_DIR/sdk-docker-$n.lock"
	flock 9
	echo "==> holding sdk-docker-$n.lock"
}

# Runs in a background subshell; always writes exactly one row file. Everything goes to the run's
# log, which the run also greps for known failure messages.
# shellcheck disable=SC2094
run_one() {
	local key=$1 lang=$2 ver=$3 tag=$4 err=$5
	local log="$out/logs/$key-$lang.log" src="$out/src/$key-$lang"
	local start status=fail detail="" rc=0 project try
	local interrupted=0 compose_up=0
	start=$(date +%s)
	finish() {
		local now
		now=$(date +%s)
		write_row "$key" "$lang" "$ver" "$tag" "$status" "$((now - start))" "$detail" || true
	}
	compose() {
		docker compose -f "$src/docker/compose.yml" -f "$src/docker/compose.published.yml" \
			-p "$project" --profile "$lang" "$@" 9>&-
	}
	cleanup() {
		if [ "$compose_up" -eq 1 ]; then
			if [ "$status" != pass ]; then
				compose logs --no-color --timestamps >"$out/logs/$key-$lang.compose.log" 2>&1 || true
			fi
			compose down -v --remove-orphans >>"$log" 2>&1 || true
			compose_up=0
		fi
	}
	trap 'interrupted=1' TERM INT
	{
		echo "==> $key $lang version=$ver tag=$tag ($(date -u +%Y-%m-%dT%H:%M:%SZ))"
		if [ "$err" != "-" ]; then
			detail=$err
			echo "error: $err"
			finish
			return 0
		fi

		rc=1
		for try in 1 2 3; do
			[ "$interrupted" -eq 0 ] || break
			echo "==> git clone --depth 1 --branch $tag https://github.com/$ORG/$key.git (try $try)"
			if [ -e "$src" ]; then
				echo "error: $src already exists"
				break
			fi
			rc=0
			git -c advice.detachedHead=false clone --quiet --depth 1 --single-branch \
				--branch "$tag" "https://github.com/$ORG/$key.git" "$src" 9>&- || rc=$?
			[ "$rc" -ne 0 ] || break
			if grep -q "Remote branch $tag not found" "$log" 2>/dev/null; then break; fi
			sleep $((try * 5))
		done
		if [ "$rc" -ne 0 ] || [ ! -d "$src" ]; then
			if grep -q "Remote branch $tag not found" "$log" 2>/dev/null; then
				detail="release tag $tag not found in $ORG/$key"
			else
				detail="git clone of $ORG/$key at $tag failed"
			fi
			finish
			return 0
		fi
		echo "==> checked out $(git -C "$src" rev-parse HEAD) ($tag)"
		if [ ! -f "$src/docker/compose.yml" ]; then
			detail="$tag has no docker/compose.yml"
			echo "error: $detail"
			finish
			return 0
		fi
		if ! cp "$HERE/Dockerfile.published.$lang" "$HERE/compose.published.yml" "$src/docker/"; then
			detail="could not copy the published Dockerfile/compose override into $src/docker"
			finish
			return 0
		fi

		project="conf-$key-$lang-$(rand8)"
		export GROW_CONF_KEY="$key" GROW_CONF_KEY_SNAKE="${SNAKE[$key]}" GROW_CONF_PKG_VERSION="$ver"
		export GROW_CONF_IMAGE_TAG="$ver" GROW_TEST_RUN_ID="$project"
		if ! compose config -q; then
			detail="docker compose config failed (does $tag have a test-$lang service?)"
			echo "error: $detail"
			finish
			return 0
		fi

		acquire_docker_lock
		if [ "$interrupted" -eq 1 ]; then
			detail="interrupted"
			finish
			return 0
		fi
		compose_up=1
		echo "==> docker compose -p $project --profile $lang run --rm --build test-$lang"
		rc=0
		if [ "$run_timeout" -gt 0 ]; then
			timeout --kill-after=60 "$run_timeout" docker compose -f "$src/docker/compose.yml" \
				-f "$src/docker/compose.published.yml" -p "$project" --profile "$lang" \
				run --rm --build "test-$lang" 9>&- </dev/null || rc=$?
		else
			compose run --rm --build "test-$lang" </dev/null || rc=$?
		fi
		echo "==> exit $rc"
		if [ "$rc" -eq 0 ] && [ "$interrupted" -eq 0 ]; then
			status=pass
			detail="ok"
		elif [ "$interrupted" -eq 1 ]; then
			detail="interrupted"
		elif [ "$rc" -eq 124 ] || [ "$rc" -eq 137 ] && [ "$run_timeout" -gt 0 ]; then
			detail="timed out after ${run_timeout}s"
		elif grep -Eq 'failed to solve|failed to build|target test-[a-z]+: failed' "$log"; then
			detail="image build failed (exit $rc): package not installable or tests do not compile"
		else
			detail="test suite failed (exit $rc)"
		fi
		cleanup
		echo "==> $status: $detail"
		finish
	} >>"$log" 2>&1
}

# ----------------------------------------------------------------------------------- job pool
declare -a PIDS=()
# shellcheck disable=SC2317 # invoked by the INT/TERM trap
stop_all() {
	trap '' INT TERM
	say "interrupted: stopping runs (each one runs docker compose down -v)"
	local p
	for p in "${PIDS[@]}"; do
		pkill -TERM -P "$p" 2>/dev/null || true
		kill -TERM "$p" 2>/dev/null || true
	done
	wait || true
	aggregate || true
	exit 130
}

aggregate() {
	python3 - "$out" "$tasks" "$ROOT" "$version" "$langs" <<'PY'
import datetime as dt
import json
import os
import subprocess
import sys

out, tasks_path, root, version_arg, langs_arg = sys.argv[1:6]
langs = langs_arg.split()
rows = []
for line in open(tasks_path, encoding="utf-8"):
    key, lang, version, tag, _err = line.rstrip("\n").split("\t")
    path = os.path.join(out, "rows", f"{key}-{lang}.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            rows.append(json.load(fh))
    else:
        rows.append({
            "key": key, "lang": lang,
            "version": None if version == "-" else version,
            "tag": None if tag == "-" else tag,
            "status": "fail", "durationS": 0,
            "log": f"logs/{key}-{lang}.log", "detail": "not run (interrupted)",
        })
try:
    commit = subprocess.run(["git", "-C", root, "rev-parse", "HEAD"], capture_output=True,
                            text=True, check=True).stdout.strip()
except (OSError, subprocess.CalledProcessError):
    commit = ""
passed = sum(1 for r in rows if r["status"] == "pass")
doc = {
    "generatedAt": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "sdkKitCommit": commit,
    "version": version_arg,
    "rows": rows,
    "summary": {"runs": len(rows), "passed": passed},
}
with open(os.path.join(out, "results.json"), "w", encoding="utf-8") as fh:
    json.dump(doc, fh, indent=2)
    fh.write("\n")

by = {(r["key"], r["lang"]): r for r in rows}
keys = list(dict.fromkeys(r["key"] for r in rows))
md = [
    "# Published-package conformance",
    "",
    f"Generated {doc['generatedAt']} from sdk-kit {commit[:12] or 'unknown'}, "
    f"version `{version_arg}`.",
    "",
    "| key | " + " | ".join(langs) + " |",
    "| - | " + " | ".join("-" for _ in langs) + " |",
]
for key in keys:
    cells = []
    for lang in langs:
        r = by.get((key, lang))
        if r is None:
            cells.append("")
        elif r["status"] == "pass":
            cells.append(f"ok {r['version']} ({r['durationS']} s)")
        else:
            cells.append(f"**FAIL** {r['version'] or '?'}")
    md.append(f"| {key} | " + " | ".join(cells) + " |")
md += ["", f"**{passed}/{len(rows)} runs pass**", ""]
failures = [r for r in rows if r["status"] != "pass"]
if failures:
    md += ["## Failures", ""]
    for r in failures:
        extra = ""
        if os.path.exists(os.path.join(out, "logs", f"{r['key']}-{r['lang']}.compose.log")):
            extra = f", compose logs `logs/{r['key']}-{r['lang']}.compose.log`"
        md.append(f"- {r['key']} / {r['lang']} {r['version'] or '?'} (tag `{r['tag'] or '?'}`): "
                  f"{r['detail']} (log `{r['log']}`{extra})")
    md.append("")
with open(os.path.join(out, "results.md"), "w", encoding="utf-8") as fh:
    fh.write("\n".join(md))
sys.stdout.write("\n".join(md))
sys.exit(0 if passed == len(rows) else 1)
PY
}

trap stop_all INT TERM
while IFS="$(printf '\t')" read -r k l v t e; do
	while [ "$(jobs -rp | wc -l)" -ge "$jobs" ]; do
		wait -n || true
	done
	say "start $k/$l ${v} (log $out/logs/$k-$l.log)"
	run_one "$k" "$l" "$v" "$t" "$e" </dev/null &
	PIDS+=("$!")
done <"$tasks"
wait || true
trap - INT TERM

rc=0
aggregate || rc=$?
echo
say "results: $out/results.md"
exit "$rc"
