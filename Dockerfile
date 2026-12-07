# Option A - containerized multi-process setup.
# The Streamlit web client is the main process; it launches the FastMCP server
# as a supervised child process and talks to it over stdio (JSON-RPC).
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .
RUN python data/seed_db.py \
    && useradd --create-home appuser \
    && chown -R appuser /app \
    && chmod 444 data/enterprise_ops.db
USER appuser

EXPOSE 8501
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8501/_stcore/health')"
CMD ["streamlit", "run", "src/app.py", "--server.address=0.0.0.0", "--server.port=8501", "--server.headless=true"]
