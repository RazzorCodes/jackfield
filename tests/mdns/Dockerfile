# Test-only image. Build context must contain one jackfield wheel.
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
    avahi-daemon avahi-utils dbus \
    && rm -rf /var/lib/apt/lists/*
COPY *.whl /tmp/wheels/
RUN pip install --no-cache-dir --no-index /tmp/wheels/*.whl \
    && rm -rf /tmp/wheels
