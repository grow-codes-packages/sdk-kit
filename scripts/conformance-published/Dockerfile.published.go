# sdk-kit scripts/conformance-published (GRO-1385): Go suite against the PUBLISHED module.
#
# Same consumer as template/docker/Dockerfile.go, but go/integration does not use the repository
# sources through its replace directive: the replace is dropped and the module
# github.com/grow-codes-packages/${KEY}/go@v${PKG_VERSION} is resolved from proxy.golang.org (checked
# against sum.golang.org), like a user module would. Only go/integration and conformance/ are copied.
# Build context: the service repository root at the release tag.
# Build args (set by docker/compose.published.yml): KEY, KEY_SNAKE, PKG_VERSION.
FROM golang:1.26-bookworm

ARG KEY
ARG KEY_SNAKE
ARG PKG_VERSION

ENV GOFLAGS=-p=4 \
    GOTOOLCHAIN=local \
    CGO_ENABLED=0 \
    GOPROXY=https://proxy.golang.org,direct \
    GROW_CONFORMANCE_DIR=/repo/conformance/scenarios

WORKDIR /repo
COPY conformance/ conformance/
COPY go/integration/ go/integration/

# Point the consumer module at the released version, then compile the integration tests.
WORKDIR /repo/go/integration
RUN : "${KEY:?build arg KEY is required}" "${PKG_VERSION:?build arg PKG_VERSION is required}" \
    && mod="github.com/grow-codes-packages/${KEY}/go" \
    && go mod edit -dropreplace="$mod" -require="$mod@v${PKG_VERSION}" \
    && GOFLAGS="-p=4 -mod=mod" go mod tidy \
    && got=$(go list -m -f '{{.Version}}{{if .Replace}} (replaced by {{.Replace.Path}}){{end}}' "$mod") \
    && if [ "$got" != "v${PKG_VERSION}" ]; then echo "resolved $mod $got, expected v${PKG_VERSION}" >&2; cat go.mod >&2; exit 1; fi \
    && echo "resolved $mod@$got from $GOPROXY" \
    && go vet ./... \
    && go test -c -o /usr/local/bin/integration.test .

# Reads /bootstrap/env and GROW_<KEY>_URL at run time.
CMD ["/usr/local/bin/integration.test", "-test.v", "-test.count=1"]
