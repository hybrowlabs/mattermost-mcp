FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MM_MCP_BIND=0.0.0.0 \
    MM_MCP_PORT=8080

WORKDIR /app

COPY pyproject.toml LICENSE README.md /app/
COPY src /app/src

RUN site_packages="$(python -c 'import sysconfig; print(sysconfig.get_path("purelib"))')" && \
    cp -R /app/src/mattermost_mcp "${site_packages}/mattermost_mcp" && \
    chmod -R a+rX /app "${site_packages}/mattermost_mcp" && \
    groupadd --gid 10001 app && \
    useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin app

USER 10001:10001
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
  CMD ["python", "-I", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=2)"]

ENTRYPOINT ["python", "-I", "-B", "-m", "mattermost_mcp"]
