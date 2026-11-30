# syntax=docker/dockerfile:1
# The memory engine's image (ADR-016 §3.8): `cortex-memory serve`, its data on the /data volume,
# the default model inside. Built from the repository's root:
#
#   docker build -f memory/Dockerfile -t cortex-memory .
#
# It installs its dependencies from image.lock, versions and hashes pinned, then the core and the
# component from this tree, without resolving anything again.

FROM python:3.12-slim AS wheels
WORKDIR /src
COPY core/ core/
COPY memory/ memory/
RUN python -m pip wheel --no-cache-dir --no-deps --wheel-dir /wheels ./core ./memory

FROM python:3.12-slim
# BAKE_MODEL=0 builds an image without the model, for the image's own tests in CI.
ARG BAKE_MODEL=1
ENV CORTEX_MEMORY_HOME=/data \
    CORTEX_MEMORY_MODELS=/opt/models \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1
COPY memory/image.lock /tmp/image.lock
RUN python -m pip install --no-cache-dir --require-hashes --no-deps -r /tmp/image.lock && rm /tmp/image.lock
COPY --from=wheels /wheels /tmp/wheels
RUN python -m pip install --no-cache-dir --no-deps /tmp/wheels/*.whl && rm -rf /tmp/wheels \
    && python -m pip check
RUN useradd --system --uid 10001 --home-dir /data cortex && mkdir -p /data /opt/models \
    && if [ "$BAKE_MODEL" = "1" ]; then \
         CORTEX_MEMORY_HOME=/tmp/bake python -c "from cortex_memory.engine import build_embedder; from cortex_memory.settings import load; build_embedder(load())" \
         && rm -rf /tmp/bake; \
       fi \
    && chown -R cortex /data /opt/models
USER cortex
VOLUME /data
EXPOSE 6390
ENTRYPOINT ["cortex-memory"]
CMD ["serve", "--host", "0.0.0.0", "--port", "6390"]
