FROM python:3.12-slim

# javdb-cli release to bundle (see https://github.com/FlanChanXwO/javdb-cli/releases)
ARG JAVDB_CLI_VERSION=0.8.5
ARG TARGETARCH

RUN apt-get update \
    && apt-get install -y --no-install-recommends curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Install the javdb-cli binary for the build architecture, verified
# against the release's own checksums.txt.
RUN set -eux; \
    cd /tmp; \
    file="javdb-cli_${JAVDB_CLI_VERSION}_linux_${TARGETARCH}.tar.gz"; \
    base="https://github.com/FlanChanXwO/javdb-cli/releases/download/v${JAVDB_CLI_VERSION}"; \
    curl -fsSLO "${base}/${file}"; \
    curl -fsSLO "${base}/checksums.txt"; \
    grep " ${file}\$" checksums.txt | sha256sum -c -; \
    tar -xzf "${file}" -C /usr/local/bin javdb; \
    chmod +x /usr/local/bin/javdb; \
    rm -f "${file}" checksums.txt

RUN useradd -m -u 1000 app
WORKDIR /app
COPY api.py /app/api.py
COPY entrypoint.sh /app/entrypoint.sh
RUN chmod 644 /app/api.py && chmod 755 /app/entrypoint.sh

# Inside the container the service listens on all interfaces; the
# compose file publishes it on the host's localhost only, and the
# Bearer token guards every endpoint except /health.
ENV JAVDB_CLI=/usr/local/bin/javdb \
    JAVDB_API_BIND=0.0.0.0 \
    JAVDB_API_PORT=18899 \
    HOME=/home/app

USER app
# javdb-cli keeps its login session in ~/.javdb-cli — persist it.
VOLUME /home/app/.javdb-cli
EXPOSE 18899

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
    CMD curl -fsS http://127.0.0.1:18899/health || exit 1

ENTRYPOINT ["/app/entrypoint.sh"]
CMD ["python3", "/app/api.py"]
