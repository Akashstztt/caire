FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ ./app/

# Run as a non-root user
RUN useradd -m -u 1000 caire && chown -R caire:caire /app
USER caire

EXPOSE 8080

# 2 workers is plenty for webhook traffic; gthread for I/O-bound K8s/HTTP calls
CMD ["gunicorn", "--workers=2", "--worker-class=gthread", "--threads=4", \
     "--bind=0.0.0.0:8080", "--timeout=60", "app.main:app"]
