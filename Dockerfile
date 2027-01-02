FROM python:3.15-slim
ARG APP_VERSION=development
ENV APP_VERSION=$APP_VERSION DATA_DIR=/data HOME=/tmp
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --disable-pip-version-check -r requirements.txt
COPY app.py docker-entrypoint.py ./
COPY static ./static
RUN groupadd --system --gid 10001 shoebox \
  && useradd --system --uid 10001 --gid 10001 --home-dir /nonexistent --shell /usr/sbin/nologin shoebox \
  && mkdir -p /data \
  && chown 10001:10001 /data
ENTRYPOINT ["python", "/app/docker-entrypoint.py"]
HEALTHCHECK --interval=30s --timeout=5s --start-period=120s --retries=3 \
  CMD ["python", "-c", "import urllib.request; response=urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3); response.close()"]
CMD ["gunicorn","-b","0.0.0.0:8000","--workers","1","--threads","8","--timeout","600","--graceful-timeout","30","--access-logfile","-","--access-logformat","%(h)s %(t)s %(m)s %(U)s %(s)s %(L)s","--error-logfile","-","--capture-output","--preload","app:app"]
