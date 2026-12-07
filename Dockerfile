# syntax=docker/dockerfile:1
# Dependencies are installed from requirements.lock with --require-hashes (regenerate with
# `uv pip compile pyproject.toml --python-version 3.12 --python-platform x86_64-unknown-linux-gnu
#  --generate-hashes -o requirements.lock`). The app itself is installed without deps.
FROM python:3.12-slim AS build
WORKDIR /src
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
COPY requirements.lock pyproject.toml ./
RUN pip install --require-hashes --only-binary=:all: --prefix=/install -r requirements.lock
COPY src ./src
RUN pip install --no-deps --prefix=/install .

FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    MALLOC_ARENA_MAX=2
ARG APP_UID=1000
ARG APP_GID=100
COPY --from=build /install /usr/local
RUN groupadd -g "${APP_GID}" -o media && useradd -u "${APP_UID}" -g "${APP_GID}" -o -M -s /usr/sbin/nologin jellybot \
 && mkdir -p /data && chown "${APP_UID}:${APP_GID}" /data
USER ${APP_UID}:${APP_GID}
WORKDIR /data
EXPOSE 8095
HEALTHCHECK --interval=60s --timeout=5s --start-period=30s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8095/healthz',timeout=4).status==200 else 1)"
ENTRYPOINT ["jellybot"]
