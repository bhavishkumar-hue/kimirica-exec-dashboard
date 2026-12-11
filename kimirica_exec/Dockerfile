# Cloud Run image for the dashboard. Deploy with .\deploy_cloudrun.ps1 (builds in Cloud Build, no Docker needed).
# No secrets.toml in the image (.gcloudignore / .dockerignore): BigQuery uses the service's own service account.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY . .

# Cloud Run passes the port in $PORT (8080).
CMD ["sh", "-c", "exec python -m streamlit run app.py --server.port=${PORT:-8080} --server.address=0.0.0.0 --server.headless=true --server.fileWatcherType=none --browser.gatherUsageStats=false"]
