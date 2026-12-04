# Build stage: sanitize Juice Shop's source (Phase 3). The raw checkout -
# whose CTF scaffolding names the vulnerabilities and holds the answer files -
# exists only in this throwaway stage; the final image receives only the
# sanitized output below. Same base image as the final stage, so no extra
# image is pulled. If the juiceshop-src submodule wasn't checked out, an empty
# folder is produced and the build still succeeds (Juice Shop stays hidden
# unless JUICESHOP_ENABLED=true anyway).
FROM mcr.microsoft.com/playwright/python:v1.60.0-noble AS juiceshop-sanitize
WORKDIR /build
COPY scripts/juiceshop_sanitize_source.py ./
COPY juiceshop-src/ ./juiceshop-src/
RUN if [ -f juiceshop-src/juice-shop/package.json ]; then \
        python3 juiceshop_sanitize_source.py juiceshop-src/juice-shop /out/sanitized-src; \
    else \
        mkdir -p /out/sanitized-src; \
    fi

FROM mcr.microsoft.com/playwright/python:v1.60.0-noble

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY api.py main.py seed.py ./
COPY blocks/ ./blocks/
COPY mattermost-src/ ./mattermost-src/
# Sanitized only - JUICESHOP.source_dir (blocks/targets.py) points here.
COPY --from=juiceshop-sanitize /out/sanitized-src/ ./benchmarks/juiceshop/sanitized-src/

RUN groupadd --gid 10001 appuser \
    && useradd --uid 10001 --gid appuser --shell /bin/bash --create-home appuser \
    && chown -R appuser:appuser /app
USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python3 -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://localhost:8000/api/health', timeout=3).status == 200 else 1)"

CMD ["uvicorn", "api:app", "--host", "0.0.0.0", "--port", "8000"]
