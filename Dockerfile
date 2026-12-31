FROM python:3.13-slim
RUN pip install --no-cache-dir fastapi==0.170.8 uvicorn==0.58.0 tzdata==2026.6 "garminconnect[workout]==0.3.23" curl_cffi==0.18.0
WORKDIR /app
COPY server.py index.html icon.svg touch.png sample-plan.json test_server.py ./
ENV PYTHONDONTWRITEBYTECODE=1 FIT_DB=/data/fitness.db TZ=America/Chicago
USER 99:100
EXPOSE 8080
HEALTHCHECK --interval=60s --timeout=5s CMD ["python", "-c", "import urllib.request as u; u.urlopen('http://127.0.0.1:8080/health')"]
CMD ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8080", "--no-access-log"]
