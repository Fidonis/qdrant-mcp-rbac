# syntax=docker/dockerfile:1

# ---- builder: resolve and install dependencies into an isolated venv ----
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS builder

# Pinned uv release so dependency resolution is reproducible across rebuilds.
COPY --from=ghcr.io/astral-sh/uv:0.9.24 /uv /usr/local/bin/uv

# UV_LINK_MODE=copy avoids hardlink warnings when the cache and target differ.
# UV_PYTHON_DOWNLOADS=never forces use of the interpreter from the base image.
ENV UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv

WORKDIR /build

# Copy only the dependency manifests first so this layer stays cached when
# application code changes but dependencies do not.
COPY src/pyproject.toml src/uv.lock ./
# The papaia kit is installed from its vendored wheel (src/kit.lock), not
# from an index.
COPY src/vendor ./vendor

# --frozen fails the build if uv.lock is out of sync with pyproject.toml,
# guaranteeing the image is built against pinned, reproducible versions.
RUN uv sync --frozen --no-dev

# ---- runtime: minimal image with just the venv and the application code ----
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS runtime

# PATH puts the venv first; the two PYTHON* vars keep the container quiet and
# stateless (no .pyc files, unbuffered stdout for predictable log capture).
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/opt/venv/bin:$PATH"

# Debian security fixes the base image does not carry yet, each raised to
# exactly the fixed version (nothing else is upgraded):
#   libzstd1                 1.5.7+dfsg-1+deb13u1  CVE-2026-124851
#   libssl3t64               3.5.10-1~deb13u1      CVE-2026-107494, CVE-2026-124709 (DSA-6682-1)
#   openssl                  3.5.10-1~deb13u1      CVE-2026-107494, CVE-2026-124709 (DSA-6682-1)
#   openssl-provider-legacy  3.5.10-1~deb13u1      CVE-2026-107494, CVE-2026-124709 (DSA-6682-1)
#   libc6                    2.41-12+deb13u6       CVE-2026-136270 and seven lower glibc CVEs
#   libc-bin                 2.41-12+deb13u6       CVE-2026-136270 and seven lower glibc CVEs
#   login.defs               1:4.17.5-0+deb13u1    CVE-2026-135901, CVE-2026-150246 (DSA-6714-1)
#   passwd                   1:4.17.5-0+deb13u1    CVE-2026-135901, CVE-2026-150246 (DSA-6714-1)
# Drop a line once the python:3.12-slim base ships the version itself.
RUN apt-get update \
    && apt-get install -y --no-install-recommends --only-upgrade \
        libzstd1=1.5.7+dfsg-1+deb13u1 \
        libssl3t64=3.5.10-1~deb13u1 \
        openssl=3.5.10-1~deb13u1 \
        openssl-provider-legacy=3.5.10-1~deb13u1 \
        libc6=2.41-12+deb13u6 \
        libc-bin=2.41-12+deb13u6 \
        login.defs=1:4.17.5-0+deb13u1 \
        passwd=1:4.17.5-0+deb13u1 \
    && rm -rf /var/lib/apt/lists/*

# The MCP server needs no root capabilities; run it as an unprivileged user.
# uid and gid stay 999, the ids the system account had before, and USER names
# them as numbers so a runtime can tell that the user is not root.
RUN groupadd --system --gid 999 app \
    && useradd --system --uid 999 --gid app --home-dir /app --shell /usr/sbin/nologin app \
    && install -d -o 999 -g 999 -m 0700 /var/lib/qdrant-mcp-rbac

# The audit outbox (AUDIT_OUTBOX_PATH) belongs on a volume mounted here; a new
# named volume takes over the owner and mode of this folder.
VOLUME ["/var/lib/qdrant-mcp-rbac"]

WORKDIR /app

COPY --from=builder /opt/venv /opt/venv
COPY src/ /app/

USER 999:999

# Ownership marker read by the MCP Registry at publish time; the value MUST
# equal the `name` field in server.json or the publish is rejected.
LABEL io.modelcontextprotocol.server.name="de.fidonis/qdrant-mcp-rbac"

# streamable-http transport default port (see MCP_PORT in docker/.env.example).
EXPOSE 8000

# /health is auth-exempt. sh -c lets the healthcheck read MCP_PORT at runtime
# so the check stays correct when the port is changed via docker/.env.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["sh", "-c", "python -c 'import urllib.request,os,sys; sys.exit(0 if urllib.request.urlopen(\"http://localhost:\"+os.environ.get(\"MCP_PORT\",\"8000\")+\"/health\",timeout=3).status==200 else 1)'"]

# main.py uses relative imports, so the process must run from /app.
CMD ["python", "main.py"]
