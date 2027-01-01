FROM python:3.12-slim
ARG APP_VERSION=development
ENV APP_VERSION=$APP_VERSION
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
CMD ["gunicorn","-b","0.0.0.0:8000","--threads","8","--timeout","600","--preload","app:app"]
