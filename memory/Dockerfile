# The memory engine's image (ADR-016 §3.8): `cortex-memory serve`, its data on the /data volume,
# the default model inside. Built from the repository's root:
#
#   docker build -f memory/Dockerfile -t cortex-memory .
#
# It installs its dependencies from image.lock, versions and hashes pinned, then the core and the
# component from this tree, without resolving anything again. Its base is named by its digest, which
# is what a build reads; a new one is taken with each version (docs/memory/publishing.md).
ARG PYTHON=python:3.12.16-slim-trixie@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76

FROM --platform=$BUILDPLATFORM $PYTHON AS wheels
WORKDIR /src
COPY core/ core/
COPY memory/ memory/
RUN python -m pip wheel --no-cache-dir --no-deps --wheel-dir /wheels ./core ./memory

# The model's files are the same on every platform: they are fetched, and loaded once, by the
# machine that builds — never by an emulated one, where loading a model can crash.
FROM --platform=$BUILDPLATFORM $PYTHON AS model
# BAKE_MODEL=0 builds an image without the model, for the image's own tests in CI.
ARG BAKE_MODEL=1
COPY memory/image.lock /tmp/image.lock
COPY --from=wheels /wheels /tmp/wheels
RUN mkdir -p /opt/models \
    && if [ "$BAKE_MODEL" = "1" ]; then \
         python -m pip install --no-cache-dir --require-hashes --no-deps -r /tmp/image.lock \
         && python -m pip install --no-cache-dir --no-deps /tmp/wheels/*.whl \
         && CORTEX_MEMORY_HOME=/tmp/bake CORTEX_MEMORY_MODELS=/opt/models \
            python -c "from cortex_memory.engine import build_embedder; from cortex_memory.settings import load, model_of; settings = load(); build_embedder(model_of(settings), settings)"; \
       fi

FROM $PYTHON
ENV CORTEX_MEMORY_HOME=/data \
    CORTEX_MEMORY_MODELS=/opt/models \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1
COPY memory/image.lock /tmp/image.lock
RUN python -m pip install --no-cache-dir --require-hashes --no-deps -r /tmp/image.lock && rm /tmp/image.lock
COPY --from=wheels /wheels /tmp/wheels
RUN python -m pip install --no-cache-dir --no-deps /tmp/wheels/*.whl && rm -rf /tmp/wheels \
    && python -m pip check
RUN useradd --system --uid 10001 --home-dir /data cortex && mkdir -p /data && chown cortex /data
COPY --from=model --chown=cortex /opt/models /opt/models
USER cortex
VOLUME /data
EXPOSE 6390
ENTRYPOINT ["cortex-memory"]
CMD ["serve", "--host", "0.0.0.0", "--port", "6390"]
