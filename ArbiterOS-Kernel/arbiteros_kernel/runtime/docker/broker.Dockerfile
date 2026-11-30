FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
RUN apt-get update && apt-get install -y --no-install-recommends iptables util-linux ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd -g 1001 broker && useradd -u 1001 -g 1001 -M broker
WORKDIR /opt/arbiteros
COPY __init__.py profile.py identity.py broker.py control.py ./arbiteros_kernel/runtime/
RUN touch arbiteros_kernel/__init__.py
COPY docker/guard.sh /usr/local/bin/arbiteros-network-guard
RUN chmod 755 /usr/local/bin/arbiteros-network-guard
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
HEALTHCHECK --interval=1s --timeout=2s --retries=15 CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8081/health', timeout=1).read()"
ENTRYPOINT ["/usr/local/bin/arbiteros-network-guard"]
