# syntax=docker/dockerfile:1
# =============================================================================
# Prototype Lintro service image (issue #4). Not published; build locally.
# =============================================================================
# Polls GitHub over outbound HTTPS and runs `lintro review` per new PR head.
# Exposes no port. Holds no credential: tokens arrive at runtime as
# environment variables or *_FILE paths (see lintro_service/README.md).
#
# Default review transport is `api` (provider SDKs from the `ai` extra).
# Build with --build-arg WITH_CLAUDE_CLI=true to add the Claude Code CLI for
# `LINTRO_SERVICE_TRANSPORT=cli` with CLAUDE_CODE_OAUTH_TOKEN.
# Same pinned base as the repository Dockerfile's `base` stage.
FROM python:3.15-slim@sha256:b70a7fb3e60ceaf202ec9643be7d05cfddd334840ec58c54cda64242d743e41d

ARG UV_VERSION=0.13.17
ARG GH_VERSION=2.106.1
ARG WITH_CLAUDE_CLI=false
ARG CLAUDE_CODE_VERSION=latest

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    PATH="/app/.venv/bin:${PATH}" \
    LINTRO_SERVICE_DATA_DIR=/data

SHELL ["/bin/bash", "-o", "pipefail", "-c"]

# hadolint ignore=DL3008
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl git && \
    apt-get clean && rm -rf /var/lib/apt/lists/*

# uv and gh from their GitHub releases, checksum-verified.
# hadolint ignore=DL3003
RUN ARCH="$(uname -m)" && \
    case "$ARCH" in x86_64) UV_ARCH=x86_64; GH_ARCH=amd64;; aarch64) UV_ARCH=aarch64; GH_ARCH=arm64;; \
      *) echo "unsupported arch $ARCH"; exit 1;; esac && \
    cd /tmp && \
    UV_TAR="uv-${UV_ARCH}-unknown-linux-gnu.tar.gz" && \
    curl -fsSLO --retry 5 "https://github.com/astral-sh/uv/releases/download/${UV_VERSION}/${UV_TAR}" && \
    curl -fsSLO --retry 5 "https://github.com/astral-sh/uv/releases/download/${UV_VERSION}/${UV_TAR}.sha256" && \
    sha256sum -c "${UV_TAR}.sha256" && tar -xzf "${UV_TAR}" && \
    mv "uv-${UV_ARCH}-unknown-linux-gnu/uv" /usr/local/bin/uv && \
    GH_TAR="gh_${GH_VERSION}_linux_${GH_ARCH}.tar.gz" && \
    curl -fsSLO --retry 5 "https://github.com/cli/cli/releases/download/v${GH_VERSION}/${GH_TAR}" && \
    curl -fsSLO --retry 5 "https://github.com/cli/cli/releases/download/v${GH_VERSION}/gh_${GH_VERSION}_checksums.txt" && \
    grep " ${GH_TAR}\$" "gh_${GH_VERSION}_checksums.txt" | sha256sum -c - && \
    tar -xzf "${GH_TAR}" && mv "gh_${GH_VERSION}_linux_${GH_ARCH}/bin/gh" /usr/local/bin/gh && \
    rm -rf /tmp/* && uv --version && gh --version

# hadolint ignore=DL3008,DL3016
RUN if [ "$WITH_CLAUDE_CLI" = "true" ]; then \
      apt-get update && apt-get install -y --no-install-recommends nodejs npm && \
      npm install -g "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" && \
      npm cache clean --force && apt-get clean && rm -rf /var/lib/apt/lists/* && \
      claude --version; \
    fi

WORKDIR /app

COPY pyproject.toml uv.lock package.json /app/
COPY lintro/ /app/lintro/
COPY lintro_build/ /app/lintro_build/
COPY requirements-semgrep.txt /app/requirements-semgrep.txt

# Runtime only: no dev group; the `ai` extra brings the provider SDKs
# (the default `ai-runtime` group restores docstring-parser-fork, #2378).
RUN uv sync --frozen --no-dev --extra ai --no-progress && (uv cache clean || true)

COPY lintro_service/ /app/lintro_service/

# System-level git config: $HOME is a tmpfs at runtime (read-only rootfs).
# The identity is never used to commit; it keeps worktree operations quiet.
RUN git config --system user.name lintro-service && \
    git config --system user.email lintro-service@localhost && \
    useradd --create-home --uid 10001 lintro && \
    mkdir -p /data && chown -R lintro:lintro /app /data
USER 10001:10001

VOLUME ["/data"]

HEALTHCHECK --interval=60s --timeout=10s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import lintro_service.service"]

ENTRYPOINT ["python", "-m", "lintro_service"]
CMD ["run"]
