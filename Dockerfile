# Hardened, Cloud Run-ready image for pytestgen-ai Web Playground & API (Service A).
# Secrets (e.g., GROQ_API_KEY) must ONLY be injected at runtime via
# Cloud Run / Secret Manager — never baked into the image.
# Set SANDBOX_RUNNER_URL to Service B's Cloud Run URL (built from Dockerfile.runner)
# so untrusted pytest execution runs in a separate zero-secret gVisor container.

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PORT=8080

# Dedicated non-root user so app code in /app stays read-only at runtime
RUN groupadd --gid 10001 appgroup \
    && useradd --uid 10001 --gid appgroup --home-dir /tmp --shell /sbin/nologin appuser

WORKDIR /app

# Copy package metadata, source, and built-in playground samples
COPY pyproject.toml README.md ./
COPY pytestgen_ai/ ./pytestgen_ai/
COPY samples/prod/ ./samples/prod/

# Editable install keeps pytestgen_ai rooted at /app so samples_registry.py
# resolves /app/samples/prod while site-packages holds all runtime dependencies.
RUN pip install --no-cache-dir -e ".[api,prod-test]" \
    && chmod -R a+rX /app

USER appuser

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\", \"8080\")}/health', timeout=3)" || exit 1

# Single worker keeps RAM low and shares the in-memory sliding-window quota;
# exec ensures uvicorn is PID 1 and handles Cloud Run SIGTERM gracefully.
CMD ["sh", "-c", "exec uvicorn pytestgen_ai.api:app --host 0.0.0.0 --port ${PORT:-8080} --workers 1 --proxy-headers --forwarded-allow-ips='*'"]
