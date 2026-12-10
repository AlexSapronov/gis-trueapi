FROM python:3.12.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN apt-get update && apt-get install -y --no-install-recommends fonts-dejavu-core poppler-utils \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 warehouse && useradd --uid 10001 --gid 10001 --no-create-home warehouse \
    && mkdir /data && chown 10001:10001 /data
WORKDIR /app
COPY requirements-lock.txt .
RUN pip install --no-cache-dir -r requirements-lock.txt
COPY . .
USER 10001:10001
VOLUME /data
EXPOSE 8000
CMD ["python", "-m", "deploy.home-test.boot"]
