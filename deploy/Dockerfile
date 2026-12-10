# WorkBench API + timers. Single writer to a SQLite file on a LOCAL volume (not SMB/NFS).
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    WORKBENCH_DB=/data/workbench.sqlite

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 workbench \
    && useradd --uid 10001 --gid 10001 --home-dir /data --shell /usr/sbin/nologin workbench \
    && mkdir -p /data \
    && chown -R workbench:workbench /data

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
COPY db ./db
COPY host/coding-progress ./host/coding-progress

RUN python -m pip install --no-cache-dir . && python -m pip check

VOLUME ["/data"]
EXPOSE 8790 8791

USER workbench

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import json, sys, urllib.request; opener = urllib.request.build_opener(urllib.request.ProxyHandler({})); resp = opener.open('http://127.0.0.1:8790/healthz', timeout=4); data = json.loads(resp.read().decode('utf-8')); sys.exit(0 if resp.status == 200 and data.get('ok') is True else 1)"

ENTRYPOINT ["workdesk"]
CMD ["serve", "--host", "0.0.0.0", "--port", "8790"]
