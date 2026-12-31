# The bridge itself. Build from the top of the repository:
#   docker build -f container/bridge/Dockerfile .
FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76

COPY bridge/requirements.txt container/bridge/constraints.txt /tmp/requirements/
RUN pip install --no-cache-dir --only-binary :all: \
        -r /tmp/requirements/requirements.txt -c /tmp/requirements/constraints.txt \
    && rm -r /tmp/requirements

COPY bridge /app
RUN chmod -R a=rX /app && install -d -o 10001 -g 10001 /var/lib/talk-sip-bridge

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 10001:10001
WORKDIR /app
VOLUME /var/lib/talk-sip-bridge
CMD ["python", "daemon.py"]
