# sdk-kit scripts/conformance-published (GRO-1385): Java suite against the PUBLISHED artifact.
#
# Same consumer as template/docker/Dockerfile.java, but there is no `mvn install` of the
# repository: java/integration depends on codes.grow.packages:${KEY}:${PKG_VERSION} and Maven
# resolves it from Maven Central at build time, then runs the conformance suite offline against
# the service from docker/compose.yml. Build context: the service repository root at the release tag.
# Build args (set by docker/compose.published.yml): KEY, KEY_SNAKE, PKG_VERSION.
FROM maven:3.10-eclipse-temurin-21

ARG KEY
ARG KEY_SNAKE
ARG PKG_VERSION

ENV MAVEN_ARGS="-B -T 1 --no-transfer-progress" \
    GROW_CONFORMANCE_DIR=/repo/conformance/scenarios

WORKDIR /repo
COPY conformance/ conformance/
COPY java/integration/ java/integration/

# Resolve the released artifact from Maven Central and compile the integration tests. Without a
# service every test is skipped; the run downloads the surefire JUnit provider so the container
# works offline. The jar check proves the artifact came from the remote repository (nothing local
# was installed).
WORKDIR /repo/java/integration
RUN : "${KEY:?build arg KEY is required}" "${PKG_VERSION:?build arg PKG_VERSION is required}" \
    && mvn -Dsdk.version="${PKG_VERSION}" -Dintegration.failIfNoTests=false test \
    && repo="$(mvn -q help:evaluate -Dexpression=settings.localRepository -DforceStdout)" \
    && jar="$repo/codes/grow/packages/${KEY}/${PKG_VERSION}/${KEY}-${PKG_VERSION}.jar" \
    && if [ ! -f "$jar" ]; then echo "codes.grow.packages:${KEY}:${PKG_VERSION} was not resolved ($jar missing)" >&2; exit 1; fi \
    && if ! grep -q 'central' "$(dirname "$jar")/_remote.repositories"; then \
         echo "codes.grow.packages:${KEY}:${PKG_VERSION} did not come from Maven Central:" >&2; \
         cat "$(dirname "$jar")/_remote.repositories" >&2; exit 1; \
       fi \
    && echo "resolved codes.grow.packages:${KEY}:${PKG_VERSION} from Maven Central" \
    && printf '%s' "${PKG_VERSION}" > .sdk-version

# Reads /bootstrap/env and GROW_<KEY>_URL at run time.
CMD ["sh", "-c", "exec mvn -o -Dsdk.version=\"$(cat .sdk-version)\" test"]
