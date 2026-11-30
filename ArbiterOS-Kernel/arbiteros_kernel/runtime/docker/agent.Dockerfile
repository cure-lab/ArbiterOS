FROM node:22-bookworm-slim@sha256:be979e5523c76fa4d5ca4ebd3099078f220aa47ec39c48ad5b5df9314debd6eb
ARG CODEX_VERSION=0.133.0
RUN apt-get update && apt-get install -y --no-install-recommends python3 git curl ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && npm install -g @openai/codex@${CODEX_VERSION} \
    && npm cache clean --force
RUN mkdir -p /workspace /home/agent && chown 1000:1000 /workspace /home/agent
ENV HOME=/home/agent CODEX_HOME=/home/agent/.codex
WORKDIR /workspace
USER 1000:1000
ENTRYPOINT ["codex"]
