# Runtime image for the Incident Platform API. The demo applications keep
# their own images and Compose projects under apps/.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/shared/python:/app/services/incident-platform:/app/services/intelligence-engine

WORKDIR /app

COPY services/incident-platform/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt \
    && useradd --system --uid 10001 --create-home ii \
    && mkdir -p /var/lib/ii/models \
    && chown -R 10001:10001 /var/lib/ii

# Keep repository-relative runtime assets intact: database/migrations,
# scenarios, shared contracts, and frontend/incident-room.
COPY --chown=10001:10001 . /app

USER 10001:10001
EXPOSE 8000

CMD ["sh", "-ec", "python scripts/setup/migrate.py && exec uvicorn --factory ii_platform.api.app:create_app --host 0.0.0.0 --port 8000"]
