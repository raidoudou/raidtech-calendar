FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Europe/Paris

WORKDIR /app
COPY requirements.txt constraints.txt ./
RUN pip install --no-cache-dir -r requirements.txt -c constraints.txt
COPY app.py .
COPY templates ./templates
COPY static ./static

EXPOSE 30050
HEALTHCHECK --interval=5m --timeout=10s --start-period=30s \
  CMD python -c "import urllib.request,sys; urllib.request.urlopen('http://127.0.0.1:30050/health', timeout=8)" || exit 1

# One worker only: the sync and digest threads live inside the worker process.
CMD ["gunicorn", "--workers", "1", "--threads", "4", "--bind", "0.0.0.0:30050", "--timeout", "60", "app:app"]
