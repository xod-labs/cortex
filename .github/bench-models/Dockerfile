# The second bench's image: sentence-transformers on the CPU, and the engine's own dependencies.
FROM python:3.12-slim
ARG REQUIREMENTS=requirements.txt
COPY ${REQUIREMENTS} /requirements.txt
RUN pip install --no-cache-dir --disable-pip-version-check -r /requirements.txt
