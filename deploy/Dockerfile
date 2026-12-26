# syntax=docker/dockerfile:1
#
# remedy-agent image. Two final targets:
#   runtime    Python, Node.js, Java, Go, Rust, uv, npm, pnpm, yarn, ruff and Biome (default)
#   agentcore  the same, split into two users by an entry script, for AgentCore
#
# Versions come from deploy/versions.env. Build with `just image <target>` or CI, which pass
# every line of that file as a build argument.

ARG PYTHON_IMAGE
ARG UV_IMAGE
ARG JAVA_IMAGE
ARG JDK_IMAGE
ARG GO_IMAGE
ARG RUST_IMAGE
ARG SCANNER_IMAGE
ARG NODE_IMAGE
ARG RUFF_VERSION
ARG BIOME_VERSION
ARG PNPM_VERSION
ARG YARN_VERSION
ARG NPM_VERSION
ARG VERSION=0.0.0-dev
ARG REVISION=unknown
ARG CREATED=unknown
ARG SOURCE_URL=unknown

FROM ${UV_IMAGE} AS uv

# Temurin JRE 21: the scanner's generic distribution needs Java 21 for current servers.
# The jammy userland (glibc 2.35) is older than bookworm (2.36), so the copied JRE runs here.
FROM ${JAVA_IMAGE} AS jre

# The JDK compiles repository Java. Same Jammy userland as the JRE so it runs here.
FROM ${JDK_IMAGE} AS jdk

# Official Go toolchain, copied without its base image's build tools.
FROM ${GO_IMAGE} AS go

# Official Rust image installs the minimal profile; clippy is a separate component.
FROM ${RUST_IMAGE} AS rust
RUN rustup component add clippy \
    && rm -rf /usr/local/rustup/downloads /usr/local/rustup/tmp \
    && chmod -R a+rX,a-w /usr/local/rustup /usr/local/cargo/bin

# The scanner image is published for amd64 only, but its generic distribution is plain
# Java and runs anywhere on the JRE above. Files are only copied out of it: a command in an
# amd64 stage would need emulation on arm64.
FROM --platform=linux/amd64 ${SCANNER_IMAGE} AS scanner-files

FROM ${PYTHON_IMAGE} AS scanner
COPY --from=scanner-files /opt/sonar-scanner /opt/sonar-scanner
RUN set -eux; \
    test -x /opt/sonar-scanner/bin/sonar-scanner; \
    if [ -d /opt/sonar-scanner/jre ]; then echo "scanner bundles a JRE: use the generic distribution" >&2; exit 1; fi; \
    if find /opt/sonar-scanner -type f -exec sh -c 'head -c 4 "$1" | grep -q "^.ELF"' _ {} \; -print | grep -q .; then \
      echo "scanner contains native binaries: it must be the generic Java distribution" >&2; exit 1; \
    fi

# Node runs the repository's build and tests, Biome, and Sonar's analyzer on arm64.
# npm is upgraded because the one in the image bundles vulnerable libraries.
FROM ${NODE_IMAGE} AS node
ARG NPM_VERSION
RUN npm install --global --no-audit --no-fund "npm@${NPM_VERSION}"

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
      org.opencontainers.image.description="Fixes SonarQube issues, verifies each fix and opens draft pull or merge requests" \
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
    RUSTUP_HOME=/usr/local/rustup \
    PATH=/opt/sonar-scanner/bin:/opt/java/openjdk/bin:/usr/local/go/bin:/opt/rust/bin:/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin \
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

# Default image: Python, JavaScript, TypeScript, Java, Go and Rust, alone or mixed.
# Compilers are needed for native modules, Python source packages and the new toolchains.
FROM base AS runtime
# Repository toolchain files must not trigger rustup or Go downloads into the read-only image.
ENV RUSTUP_TOOLCHAIN=1.88.0 \
    GOTOOLCHAIN=local
ARG RUFF_VERSION
ARG BIOME_VERSION
ARG PNPM_VERSION
ARG YARN_VERSION
RUN apt-get update \
    && apt-get install -y --no-install-recommends g++ make \
    && rm -rf /var/lib/apt/lists/*
COPY --from=uv /uv /uvx /usr/local/bin/
# JDK replaces the scanner's JRE at the same location; Java 21 and the scanner keep working.
COPY --from=jdk /opt/java/openjdk /opt/java/openjdk
COPY --from=go /usr/local/go /usr/local/go
# RUSTUP_HOME points at the read-only toolchain. CARGO_HOME stays unset so cargo uses the sandbox HOME.
COPY --from=rust /usr/local/rustup /usr/local/rustup
COPY --from=rust /usr/local/cargo/bin /opt/rust/bin
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
# Corepack runs the yarn version that a repository pins in packageManager. Only its own
# command is linked: its yarn and pnpm shims would replace the pinned ones below.
COPY --from=node /usr/local/lib/node_modules/corepack /usr/local/lib/node_modules/corepack
# ruff and Biome are the trusted mechanical fixers. They get their settings from the
# image or the command line, never from the repository.
COPY deploy/biome.json /opt/remedy/biome/biome.json
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && ln -s ../lib/node_modules/corepack/dist/corepack.js /usr/local/bin/corepack \
    && npm install --global --no-audit --no-fund --ignore-scripts \
         "@biomejs/biome@${BIOME_VERSION}" "pnpm@${PNPM_VERSION}" "yarn@${YARN_VERSION}" \
    && rm -rf /root/.npm /tmp/* \
    && UV_TOOL_DIR=/opt/uv-tools UV_TOOL_BIN_DIR=/usr/local/bin UV_PYTHON_DOWNLOADS=never \
       uv tool install "ruff==${RUFF_VERSION}" \
    && chmod -R a+rX /opt/uv-tools /opt/remedy \
    && node --version && npm --version && pnpm --version && yarn --version && corepack --version \
    && ruff --version && biome --version \
    && javac -version && go version && rustc --version && cargo --version && cargo clippy --version
WORKDIR /app
USER 10001:10001

# AgentCore has no sidecars, so the entry script starts as root and splits the container
# into two unprivileged users. Kubernetes never needs this image.
FROM runtime AS agentcore
USER 0:0
COPY --chmod=0755 deploy/agentcore/entry.sh /usr/local/bin/remedy-two-users
ENTRYPOINT ["tini", "-g", "--", "remedy-two-users"]

# Last on purpose: a build without --target must produce a non-root image.
FROM runtime AS default
