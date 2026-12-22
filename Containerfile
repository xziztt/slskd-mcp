# Pin the base image by digest for reproducible builds:
#   podman build --build-arg BASE=docker.io/library/python@sha256:<digest> -t slskd-mcp .
ARG BASE=docker.io/library/python:3.13-slim
FROM ${BASE}

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    HOST=0.0.0.0 PORT=8090 DATA_DIR=/data MUSIC_DIR=/music

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-compile . && useradd -u 1000 -m app

USER 1000
EXPOSE 8090
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request,os;urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"PORT\"]}/healthz')"
CMD ["slskd-mcp"]
