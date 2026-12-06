#!/bin/sh
# One-shot bootstrap of the cross-service scenario stack (GRO-1385).
# Runs in curlimages/curl (POSIX sh, busybox tools, curl; no jq). Idempotent: running it again
# writes a new KV version with the same data and rewrites /bootstrap/env.
#
# 1. waits for OpenBao (dev mode) and checks the root token
# 2. makes sure `secret/` is a KV v2 mount (dev mode already mounts it)
# 3. seeds secret/cross-service/config = {service_name_prefix, log_stream, greeting} and reads it back
# 4. checks the OpenObserve root login (authenticated /api/<org>/config)
# 5. writes /bootstrap/env: GROW_OPENBAO_TOKEN, GROW_OPENOBSERVE_USERNAME, GROW_OPENOBSERVE_PASSWORD
#
# Credentials are TEST-ONLY and generated per run by run.sh. They never appear in argv or output:
# curl reads them from config files under a private temp dir.
set -eu

BAO="${OPENBAO_URL:-http://openbao:8200}"
BAO_TOKEN_VALUE="${OPENBAO_TOKEN:?OPENBAO_TOKEN missing}"
MOUNT="${OPENBAO_KV_MOUNT:-secret}"
CFG_PATH="${OPENBAO_CONFIG_PATH:-cross-service/config}"
PREFIX="${SEED_SERVICE_NAME_PREFIX:-cross-service}"
STREAM="${SEED_LOG_STREAM:-cross_service}"
GREETING="${SEED_GREETING:-hello-from-openbao}"
OO="${OPENOBSERVE_URL:-http://openobserve:5080}"
OO_ORG="${OPENOBSERVE_ORG:-default}"
OO_USER="${OPENOBSERVE_EMAIL:?OPENOBSERVE_EMAIL missing}"
OO_PASS="${OPENOBSERVE_PASSWORD:?OPENOBSERVE_PASSWORD missing}"
OUT_DIR=/bootstrap
OUT="$OUT_DIR/env"
TMP="$OUT_DIR/.env.tmp"
ATTEMPTS="${BOOTSTRAP_ATTEMPTS:-90}"

log() { printf 'bootstrap: %s\n' "$*" >&2; }
die() {
	log "ERROR: $*"
	exit 1
}

umask 077
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
# Header/credential files keep secrets out of argv (visible in `ps`).
printf 'header = "X-Vault-Token: %s"\n' "$BAO_TOKEN_VALUE" >"$work/bao.curlrc"
printf 'user = "%s:%s"\n' "$OO_USER" "$OO_PASS" >"$work/oo.curlrc"

# http CURLRC METHOD URL [BODY] -> body in $work/body, prints the HTTP status ("000" = no answer)
http() {
	_rc=$1
	_method=$2
	_url=$3
	: >"$work/body"
	if [ $# -ge 4 ]; then
		_code=$(curl -sS -K "$_rc" -X "$_method" -H 'Content-Type: application/json' --data-binary "$4" \
			-o "$work/body" -w '%{http_code}' --max-time 10 "$_url" 2>/dev/null) || true
	else
		_code=$(curl -sS -K "$_rc" -X "$_method" -o "$work/body" -w '%{http_code}' --max-time 10 "$_url" 2>/dev/null) || true
	fi
	printf '%s' "${_code:-000}"
}
: >"$work/none.curlrc"

# --- 1. OpenBao answers and the token works ----------------------------------------------
i=0
until [ "$(http "$work/none.curlrc" GET "$BAO/v1/sys/health")" = "200" ]; do
	i=$((i + 1))
	[ "$i" -lt "$ATTEMPTS" ] || die "OpenBao at $BAO never became healthy"
	sleep 1
done
st=$(http "$work/bao.curlrc" GET "$BAO/v1/auth/token/lookup-self")
[ "$st" = "200" ] || die "OpenBao root token rejected (HTTP $st)"
log "OpenBao ready at $BAO"

# --- 2. KV v2 mount -------------------------------------------------------------------------
st=$(http "$work/bao.curlrc" GET "$BAO/v1/sys/mounts/$MOUNT")
if [ "$st" != "200" ]; then
	st=$(http "$work/bao.curlrc" POST "$BAO/v1/sys/mounts/$MOUNT" '{"type":"kv","options":{"version":"2"},"description":"cross-service scenario"}')
	case $st in 200 | 204) log "enabled KV v2 at $MOUNT/" ;; *) die "enabling KV v2 at $MOUNT/ failed (HTTP $st)" ;; esac
	st=$(http "$work/bao.curlrc" GET "$BAO/v1/sys/mounts/$MOUNT")
	[ "$st" = "200" ] || die "mount $MOUNT/ not readable (HTTP $st)"
fi
tr -d ' \n' <"$work/body" | grep -q '"version":"2"' || die "mount $MOUNT/ is not KV version 2"

# --- 3. seed + read back (a fresh v2 mount answers 400 "upgrading" for a moment: retry) ---
data="{\"data\":{\"service_name_prefix\":\"$PREFIX\",\"log_stream\":\"$STREAM\",\"greeting\":\"$GREETING\"}}"
i=0
until st=$(http "$work/bao.curlrc" POST "$BAO/v1/$MOUNT/data/$CFG_PATH" "$data") && [ "$st" = "200" ]; do
	i=$((i + 1))
	[ "$i" -lt 30 ] || die "writing $MOUNT/data/$CFG_PATH failed (HTTP $st)"
	sleep 1
done
st=$(http "$work/bao.curlrc" GET "$BAO/v1/$MOUNT/data/$CFG_PATH")
[ "$st" = "200" ] || die "reading back $MOUNT/data/$CFG_PATH failed (HTTP $st)"
body=$(tr -d ' \n' <"$work/body")
for kv in "\"service_name_prefix\":\"$PREFIX\"" "\"log_stream\":\"$STREAM\"" "\"greeting\":\"$GREETING\""; do
	case $body in *"$kv"*) ;; *) die "read-back of $MOUNT/$CFG_PATH lacks $kv" ;; esac
done
log "seeded $MOUNT/$CFG_PATH (KV v2: service_name_prefix, log_stream, greeting)"

# --- 4. OpenObserve login ---------------------------------------------------------------------
i=0
until [ "$(http "$work/none.curlrc" GET "$OO/healthz")" = "200" ]; do
	i=$((i + 1))
	[ "$i" -lt "$ATTEMPTS" ] || die "OpenObserve /healthz never returned 200"
	sleep 1
done
i=0
until st=$(http "$work/oo.curlrc" GET "$OO/api/$OO_ORG/config") && [ "$st" = "200" ]; do
	i=$((i + 1))
	[ "$i" -lt 30 ] || die "OpenObserve login for org $OO_ORG failed (HTTP $st)"
	sleep 1
done
oo_version=$(tr -d '\n' <"$work/body" | grep -o '"version":"[^"]*"' | head -n 1 | sed 's/^"version":"//; s/"$//')
log "OpenObserve ready at $OO (server ${oo_version:-unknown})"

# --- 5. /bootstrap/env (KEY=value, no quotes; values have no spaces or newlines) ------------
{
	echo "GROW_OPENBAO_TOKEN=$BAO_TOKEN_VALUE"
	echo "GROW_OPENOBSERVE_USERNAME=$OO_USER"
	echo "GROW_OPENOBSERVE_PASSWORD=$OO_PASS"
} >"$TMP"
# Readable by the non-root users of the app images; test-only values on a per-run volume.
chmod 0644 "$TMP"
mv -f "$TMP" "$OUT"
log "wrote $OUT ($(wc -l <"$OUT") keys)"
