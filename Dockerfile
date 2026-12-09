# Railway builds this image automatically (it detects the Dockerfile).
FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Railway injects $PORT. Default to 8000 for local docker runs.
ENV PORT=8000
CMD ["sh", "-c", "uvicorn riftbound.web.app:app --host 0.0.0.0 --port ${PORT}"]
