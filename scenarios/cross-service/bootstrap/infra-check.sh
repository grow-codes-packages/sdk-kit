#!/bin/sh
# Infrastructure-only round trip of the cross-service scenario (GRO-1385), no Grow SDK involved.
# Runs in curlimages/curl as the `infra-check` service (`run.sh --infra-only`). It does what every
# app does, with raw HTTP, so a failing app run can be told apart from a broken stack:
#   1. read secret/cross-service/config from OpenBao (token from /bootstrap/env)
#   2. send a root span `cross-service-scenario` + child `emit-logs` as OTLP/HTTP JSON to the collector
#   3. push "<greeting> <runId>" to Loki (labels service_name, scenario_run) and to OpenObserve
#      (stream from OpenBao), both carrying the trace id
#   4. read back: OpenObserve search + Loki query_range (by run id), Jaeger + Tempo by trace id
#      (both span names), 90 s timeout, 2 s interval each
# Prints exactly one stdout line `SCENARIO_RESULT {json}` (same shape as the apps); exit 0 iff ok.
# Never prints credentials (curl reads them from config files in a private temp dir).
set -eu

LANG_NAME="${SCENARIO_LANG:-infra}"
RUN_ID="${SCENARIO_RUN_ID:-000000000000}"
BAO="${GROW_OPENBAO_URL:-http://openbao:8200}"
OO="${GROW_OPENOBSERVE_URL:-http://openobserve:5080}"
OO_ORG="${GROW_OPENOBSERVE_ORG:-default}"
LOKI="${GROW_GRAFANA_LOKI_URL:-http://loki:3100}"
OTLP="${GROW_OPENTELEMETRY_COLLECTOR_URL:-http://otel-collector:4318}"
JAEGER="${GROW_JAEGER_URL:-http://jaeger:16686}"
TEMPO="${GROW_GRAFANA_TEMPO_URL:-http://tempo:3200}"
ENV_FILE="${GROW_BOOTSTRAP_ENV:-/bootstrap/env}"
TIMEOUT="${SCENARIO_WAIT_TIMEOUT:-90}"
INTERVAL="${SCENARIO_WAIT_INTERVAL:-2}"
ROOT_SPAN=cross-service-scenario
CHILD_SPAN=emit-logs

log() { printf 'infra-check: %s\n' "$*" >&2; }

umask 077
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
errors=""
add_error() {
	log "FAIL: $*"
	_e=$(printf '%s' "$*" | sed 's/\\/\\\\/g; s/"/\\"/g')
	if [ -z "$errors" ]; then errors="\"$_e\""; else errors="$errors,\"$_e\""; fi
}
env_value() { sed -n "s/^$1=//p" "$ENV_FILE" 2>/dev/null | tail -n 1; }
hex() { od -An -N"$1" -tx1 /dev/urandom | tr -d ' \n'; }
json_str() { # json_str KEY FILE -> first "KEY":"value" (values here never contain quotes)
	tr -d '\n' <"$2" | grep -o "\"$1\" *: *\"[^\"]*\"" | head -n 1 | sed "s/^\"$1\" *: *\"//; s/\"\$//"
}

# http CURLRC METHOD URL [BODY] -> body in $work/body, prints the HTTP status ("000" = no answer)
http() {
	_rc=$1
	_method=$2
	_url=$3
	: >"$work/body"
	if [ $# -ge 4 ]; then
		_code=$(curl -sS -K "$_rc" -X "$_method" -H 'Content-Type: application/json' -H 'Accept: application/json' \
			--data-binary "$4" -o "$work/body" -w '%{http_code}' --max-time 10 "$_url" 2>/dev/null) || true
	else
		_code=$(curl -sS -K "$_rc" -X "$_method" -H 'Accept: application/json' -o "$work/body" \
			-w '%{http_code}' --max-time 10 "$_url" 2>/dev/null) || true
	fi
	printf '%s' "${_code:-000}"
}

# wait_for NAME FUNCTION -> runs FUNCTION every $INTERVAL s until it succeeds or $TIMEOUT s pass
wait_for() {
	_deadline=$(($(date +%s) + TIMEOUT))
	while :; do
		if "$2"; then return 0; fi
		[ "$(date +%s)" -lt "$_deadline" ] || return 1
		sleep "$INTERVAL"
	done
}

: >"$work/none.curlrc"
[ -r "$ENV_FILE" ] || add_error "bootstrap env $ENV_FILE not readable"
printf 'header = "X-Vault-Token: %s"\n' "$(env_value GROW_OPENBAO_TOKEN)" >"$work/bao.curlrc"
printf 'user = "%s:%s"\n' "$(env_value GROW_OPENOBSERVE_USERNAME)" "$(env_value GROW_OPENOBSERVE_PASSWORD)" >"$work/oo.curlrc"

c_openbao=false c_oo=false c_loki=false c_jaeger=false c_tempo=false c_corr=false
oo_trace="" loki_trace=""

# --- 1. config from OpenBao ------------------------------------------------------------------------
prefix="" stream="" greeting=""
st=$(http "$work/bao.curlrc" GET "$BAO/v1/secret/data/cross-service/config")
if [ "$st" = "200" ]; then
	prefix=$(json_str service_name_prefix "$work/body")
	stream=$(json_str log_stream "$work/body")
	greeting=$(json_str greeting "$work/body")
fi
if [ -n "$prefix" ] && [ -n "$stream" ] && [ -n "$greeting" ]; then
	c_openbao=true
else
	add_error "openbao: secret/cross-service/config unreadable or incomplete (HTTP $st)"
	prefix=${prefix:-cross-service} stream=${stream:-cross_service} greeting=${greeting:-hello-from-openbao}
fi
service="$prefix-$LANG_NAME"
message="$greeting $RUN_ID"
log "run $RUN_ID, service $service"

# --- 2. two spans over OTLP/HTTP JSON ------------------------------------------------------------
trace_id=$(hex 16)
root_id=$(hex 8)
child_id=$(hex 8)
now=$(date +%s)
t0="${now}000000000"
t1="${now}200000000"
t2="${now}400000000"
t3="${now}500000000"
span_attrs="{\"key\":\"run\",\"value\":{\"stringValue\":\"$RUN_ID\"}},{\"key\":\"lang\",\"value\":{\"stringValue\":\"$LANG_NAME\"}}"
spans="{\"resourceSpans\":[{\"resource\":{\"attributes\":[{\"key\":\"service.name\",\"value\":{\"stringValue\":\"$service\"}}]},
\"scopeSpans\":[{\"scope\":{\"name\":\"cross-service-infra-check\"},\"spans\":[
{\"traceId\":\"$trace_id\",\"spanId\":\"$root_id\",\"name\":\"$ROOT_SPAN\",\"kind\":1,\"startTimeUnixNano\":\"$t0\",\"endTimeUnixNano\":\"$t3\",\"attributes\":[$span_attrs]},
{\"traceId\":\"$trace_id\",\"spanId\":\"$child_id\",\"parentSpanId\":\"$root_id\",\"name\":\"$CHILD_SPAN\",\"kind\":1,\"startTimeUnixNano\":\"$t1\",\"endTimeUnixNano\":\"$t2\",\"attributes\":[$span_attrs]}]}]}]}"
st=$(http "$work/none.curlrc" POST "$OTLP/v1/traces" "$spans")
[ "$st" = "200" ] || add_error "otel-collector: OTLP/HTTP export returned HTTP $st"

# --- 3. one log record to each log store ---------------------------------------------------------
st=$(http "$work/none.curlrc" POST "$LOKI/loki/api/v1/push" \
	"{\"streams\":[{\"stream\":{\"service_name\":\"$service\",\"scenario_run\":\"$RUN_ID\"},\"values\":[[\"$t2\",\"INFO $message\",{\"trace_id\":\"$trace_id\",\"span_id\":\"$child_id\",\"run\":\"$RUN_ID\",\"lang\":\"$LANG_NAME\"}]]}]}")
[ "$st" = "204" ] || [ "$st" = "200" ] || add_error "loki: push returned HTTP $st"
st=$(http "$work/oo.curlrc" POST "$OO/api/$OO_ORG/$stream/_json" \
	"[{\"level\":\"INFO\",\"message\":\"$message\",\"service_name\":\"$service\",\"run\":\"$RUN_ID\",\"lang\":\"$LANG_NAME\",\"trace_id\":\"$trace_id\",\"span_id\":\"$child_id\"}]")
[ "$st" = "200" ] || add_error "openobserve: ingest into stream $stream returned HTTP $st"

# --- 4. read back -------------------------------------------------------------------------------------
check_oo() {
	_now=$(date +%s)
	_q="{\"query\":{\"sql\":\"SELECT * FROM \\\"$stream\\\" WHERE run = '$RUN_ID'\",\"start_time\":$(((_now - 900) * 1000000)),\"end_time\":$(((_now + 60) * 1000000)),\"from\":0,\"size\":10}}"
	[ "$(http "$work/oo.curlrc" POST "$OO/api/$OO_ORG/_search?type=logs" "$_q")" = "200" ] || return 1
	grep -q "$RUN_ID" "$work/body" || return 1
	oo_trace=$(json_str trace_id "$work/body")
	[ -n "$oo_trace" ]
}
check_loki() {
	_now=$(date +%s)
	_code=$(curl -sS -G -o "$work/body" -w '%{http_code}' --max-time 10 "$LOKI/loki/api/v1/query_range" \
		--data-urlencode "query={scenario_run=\"$RUN_ID\"}" --data-urlencode "start=$((_now - 900))000000000" \
		--data-urlencode "end=$((_now + 60))000000000" --data-urlencode "limit=10" 2>/dev/null) || true
	[ "${_code:-000}" = "200" ] || return 1
	grep -q "$RUN_ID" "$work/body" || return 1
	loki_trace=$(json_str trace_id "$work/body")
	[ -n "$loki_trace" ]
}
has_both_spans() { grep -q "\"$ROOT_SPAN\"" "$work/body" && grep -q "\"$CHILD_SPAN\"" "$work/body"; }
check_jaeger() {
	[ "$(http "$work/none.curlrc" GET "$JAEGER/api/traces/$trace_id")" = "200" ] || return 1
	tr -d '\n' <"$work/body" | grep -qi "\"traceID\" *: *\"$trace_id\"" || return 1
	has_both_spans
}
check_tempo() {
	[ "$(http "$work/none.curlrc" GET "$TEMPO/api/traces/$trace_id")" = "200" ] || return 1
	has_both_spans
}

if wait_for openobserve check_oo; then c_oo=true; else add_error "openobserve: no record for run $RUN_ID in stream $stream within ${TIMEOUT}s"; fi
if wait_for loki check_loki; then c_loki=true; else add_error "loki: no line for {scenario_run=\"$RUN_ID\"} within ${TIMEOUT}s"; fi
if wait_for jaeger check_jaeger; then c_jaeger=true; else add_error "jaeger: trace $trace_id with both spans not found within ${TIMEOUT}s"; fi
if wait_for tempo check_tempo; then c_tempo=true; else add_error "tempo: trace $trace_id with both spans not found within ${TIMEOUT}s"; fi

if [ "$c_oo$c_loki$c_jaeger$c_tempo" = "truetruetruetrue" ] && [ "$oo_trace" = "$trace_id" ] && [ "$loki_trace" = "$trace_id" ]; then
	c_corr=true
else
	add_error "correlation: trace ids differ or are missing (span $trace_id, openobserve ${oo_trace:-none}, loki ${loki_trace:-none})"
fi

ok=false
[ "$c_openbao$c_oo$c_loki$c_jaeger$c_tempo$c_corr" = "truetruetruetruetruetrue" ] && ok=true
printf 'SCENARIO_RESULT {"lang":"%s","runId":"%s","serviceName":"%s","traceId":"%s","versions":{"openbao":"n/a","openobserve":"n/a","grafana-loki":"n/a","opentelemetry-collector":"n/a","jaeger":"n/a","grafana-tempo":"n/a"},"checks":{"openbaoConfig":%s,"openobserveLog":%s,"lokiLog":%s,"jaegerTrace":%s,"tempoTrace":%s,"logTraceCorrelation":%s},"errors":[%s],"ok":%s}\n' \
	"$LANG_NAME" "$RUN_ID" "$service" "$trace_id" "$c_openbao" "$c_oo" "$c_loki" "$c_jaeger" "$c_tempo" "$c_corr" "$errors" "$ok"
[ "$ok" = true ]
