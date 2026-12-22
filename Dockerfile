FROM python:3.12-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOST=0.0.0.0 PORT=8000 DATABASE_PATH=/data/data.sqlite3 AUTH_KEY_PATH=/data/.auth-key
COPY requirements.txt requirements-core.txt ./
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir -r requirements.txt && useradd -r -u 10001 speakwell && mkdir -p /data && chown -R speakwell:speakwell /data /app
COPY --chown=speakwell:speakwell app ./app
USER speakwell
EXPOSE 8000
CMD ["python", "-m", "app.server"]
