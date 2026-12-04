# WorkBench API + timers. Single writer to a SQLite file on a LOCAL volume (not SMB/NFS).
FROM python:3.13-slim
WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
COPY db ./db
COPY host/coding-progress ./host/coding-progress
RUN chmod -R a+rX /app && pip install --no-cache-dir --root-user-action=ignore -e . tzdata && chmod -R a+rX /app
ENV WORKBENCH_DB=/data/workbench.sqlite PYTHONUNBUFFERED=1
VOLUME ["/data"]
EXPOSE 8790
CMD ["python", "-m", "workdesk", "serve", "--host", "0.0.0.0", "--port", "8790"]
