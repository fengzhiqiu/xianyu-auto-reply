# Code-only release on the existing published runtime. The workflow checks
# that dependency and runtime build files match the pinned base revision.
ARG BASE_IMAGE
FROM ${BASE_IMAGE}
ARG SERVICE
COPY common /app/common
COPY ${SERVICE} /app/${SERVICE}
COPY launcher /app/launcher
