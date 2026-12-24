# syntax=docker/dockerfile:1
#
# remedy-agent image. Two final targets share one base:
#   python     uv and ruff for Python target repositories (default)
#   rust       rustup toolchain with clippy and rustfmt for Rust target repositories
#   agentcore  python with USER 0, only for isolation "uid" on AgentCore (see README)
#
# Versions come from deploy/versions.env. Build with `just image <target>` or CI, which pass
# every line of that file as a build argument.

ARG PYTHON_IMAGE
ARG UV_IMAGE
ARG JAVA_IMAGE
ARG SCANNER_IMAGE
ARG RUST_IMAGE
ARG RUFF_VERSION
ARG VERSION=0.0.0-dev
ARG REVISION=unknown
ARG CREATED=unknown
ARG SOURCE_URL=unknown

FROM ${UV_IMAGE} AS uv

# Temurin JRE 21: the scanner's generic distribution needs Java 21 for current servers.
# The jammy userland (glibc 2.35) is older than bookworm (2.36), so the copied JRE runs here.
FROM ${JAVA_IMAGE} AS jre

# The scanner is published for amd64 only. Its generic distribution is plain Java, so the
# files run on arm64 with the JRE above. Nothing native may be copied from this stage.
FROM --platform=linux/amd64 ${SCANNER_IMAGE} AS scanner
RUN set -eux; \
    test -d /opt/sonar-scanner/bin; \
    if [ -d /opt/sonar-scanner/jre ]; then echo "scanner bundles a JRE: use the generic distribution" >&2; exit 1; fi; \
    if find /opt/sonar-scanner -type f -exec sh -c 'head -c 4 "$1" | grep -q "^.ELF"' _ {} \; -print | grep -q .; then \
      echo "scanner contains native binaries: it must be the generic Java distribution" >&2; exit 1; \
    fi

# Rust toolchain from the official image, which verifies its own downloads. Installed at
# the same paths as upstream, so rustup's shims and the toolchain tree stay consistent.
FROM ${RUST_IMAGE} AS rusttoolchain
RUN rustup component add clippy rustfmt \
    && rustc --version && cargo --version && cargo clippy --version && cargo fmt --version

# Locked dependencies first, so source edits do not invalidate this layer. The project is
# installed non-editable: the agent venv must not point back at /app/src.
FROM ${PYTHON_IMAGE} AS builder
COPY --from=uv /uv /uvx /usr/local/bin/
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-editable --no-install-project
COPY src/ ./src/
RUN uv sync --frozen --no-dev --no-editable

FROM ${PYTHON_IMAGE} AS base
ARG VERSION
ARG REVISION
ARG CREATED
ARG SOURCE_URL
LABEL org.opencontainers.image.title="remedy-agent" \
      org.opencontainers.image.description="Fixes SonarQube issues, verifies each fix and opens draft GitHub pull requests" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}" \
      org.opencontainers.image.created="${CREATED}" \
      org.opencontainers.image.source="${SOURCE_URL}" \
      org.opencontainers.image.licenses="Apache-2.0"

# tini: PID 1 signal forwarding. git: clone, diff and apply patches.
# uid 10001 has no login. HOME is /tmp, an emptyDir in Kubernetes.
# /work holds checkouts and is shared with the workspace sidecar.
# /var/lib/remedy is PRIVATE to the agent: git metadata, scans, results, scanner cache.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates git tini \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10001 remedy \
    && useradd --system --uid 10001 --gid 10001 --no-create-home --home-dir /tmp --shell /usr/sbin/nologin remedy \
    && mkdir -p /work /var/lib/remedy \
    && chown 10001:10001 /work /var/lib/remedy \
    && chmod 0700 /var/lib/remedy

COPY --from=jre /opt/java/openjdk /opt/java/openjdk
COPY --from=scanner /opt/sonar-scanner /opt/sonar-scanner
COPY --from=builder /app /app

# The agent venv is NOT on PATH: a target repository's `python` must not resolve to the
# agent's interpreter. Only the console script is linked in.
ENV JAVA_HOME=/opt/java/openjdk \
    PATH=/opt/sonar-scanner/bin:/opt/java/openjdk/bin:/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/tmp \
    REMEDY_WORK_DIR=/work \
    REMEDY_STATE_DIR=/var/lib/remedy
RUN ln -s /app/.venv/bin/remedy /usr/local/bin/remedy \
    && java -version \
    && remedy --help >/dev/null \
    && test -x /opt/sonar-scanner/bin/sonar-scanner

WORKDIR /app
EXPOSE 8080 8081
# Kubernetes and AgentCore probe the process. A Docker healthcheck would only duplicate that.
HEALTHCHECK NONE
ENTRYPOINT ["tini", "--", "remedy"]
CMD ["serve", "--host", "0.0.0.0", "--port", "8080", "--missions-dir", "/etc/remedy/missions"]

FROM base AS rust
# rustc links through the system C compiler; many crates also need pkg-config.
RUN apt-get update \
    && apt-get install -y --no-install-recommends gcc libc6-dev pkg-config \
    && rm -rf /var/lib/apt/lists/*
COPY --from=rusttoolchain /usr/local/rustup /opt/rustup
COPY --from=rusttoolchain /usr/local/cargo/bin /opt/cargo/bin
# No CARGO_HOME here: the sidecar (uid 10002, read-only root) keeps cargo's default under HOME.
# RUSTUP_HOME is read-only at runtime; the toolchain is already complete.
ENV RUSTUP_HOME=/opt/rustup \
    PATH=/opt/cargo/bin:$PATH
WORKDIR /app
USER 10001:10001

# ruff is installed outside the agent venv for command fixers.
FROM base AS python
COPY --from=uv /uv /uvx /usr/local/bin/
RUN UV_TOOL_DIR=/opt/uv-tools UV_TOOL_BIN_DIR=/usr/local/bin UV_PYTHON_DOWNLOADS=never \
    uv tool install "ruff==${RUFF_VERSION}" \
    && ruff --version \
    && chmod -R a+rX /opt/uv-tools
WORKDIR /app
USER 10001:10001

# Only for isolation "uid" on AgentCore: the process must start as root to drop to
# sandbox_uid for build and test commands. Kubernetes uses "sidecar" and never needs it.
FROM python AS agentcore
USER 0:0

# Last on purpose: a build without --target must produce a non-root image.
FROM python AS default
