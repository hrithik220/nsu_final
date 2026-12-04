# NeuraFlow - Water Loss & Leak Prioritization Command Platform
#
# CPU-only image. No GPU. Python 3.10 slim base.
#
# NOTE ON VERIFICATION: this Dockerfile was authored but NOT executed, because
# Docker is not installed on the development machine. See docs/DEPLOYMENT.md.
#
# Build & run:
#   docker build -t neuraflow:1.0.0 .
#   docker run --rm -p 8077:8077 neuraflow:1.0.0
#
# With compose (from the repository root):
#   docker compose up --build
#
# The Data_Pack is expected at ./data_pack/Data_Pack (see docker-compose.yml).

FROM python:3.10-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    NEURAFLOW_DATA_PACK=/app/data_pack/Data_Pack \
    NEURAFLOW_VAR_DIR=/app/var \
    NEURAFLOW_LOG_LEVEL=INFO

WORKDIR /app

# Install dependencies first so the layer is cached across source edits.
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir --disable-pip-version-check -r /app/requirements.txt

# Application source.
COPY src /app/src

# Data pack (read-only at runtime; never modified by the app).
COPY data_pack /app/data_pack

# Writable state directory for the SQLite database and logs.
RUN mkdir -p /app/var /app/var/scenarios

EXPOSE 8077

HEALTHCHECK --interval=15s --timeout=5s --start-period=40s --retries=5 \
    CMD python -c "import httpx,sys; sys.exit(0 if httpx.get('http://127.0.0.1:8077/health', timeout=4).status_code==200 else 1)"

CMD ["python", "-m", "uvicorn", "neuraflow.api:app", "--host", "0.0.0.0", "--port", "8077"]
