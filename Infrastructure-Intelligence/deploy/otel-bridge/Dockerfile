FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY scripts/otel/prometheus_bridge.py /app/prometheus_bridge.py
USER 10001:10001
CMD ["python", "/app/prometheus_bridge.py"]
