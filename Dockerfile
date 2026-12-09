# Build: docker build --pull --build-arg PATCHED_AT=$(date +%s) --build-arg REVISION=$(git rev-parse HEAD) -t kasa-agent .
# Run:   docker run -d --name kasa-agent --restart unless-stopped \
#     --env-file agent.env \
#     -v kasa-agent-data:/var/lib/kasa-agent \
#     -p 8765:8765 \
#     kasa-agent
#
# agent.env holds the settings in .env.example (the deploy workflow renders it from repo variables and secrets).

FROM python:3.13-slim-trixie

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
ENV TZ=America/New_York

ARG DEBIAN_FRONTEND=noninteractive
ARG PATCHED_AT=unknown
RUN echo "Patching the base OS ($PATCHED_AT)" \
 && apt-get update \
 && apt-get -y full-upgrade \
 && apt-get install -y --no-install-recommends ca-certificates tzdata \
 && ln -snf "/usr/share/zoneinfo/$TZ" /etc/localtime && echo "$TZ" > /etc/timezone \
 && apt-get clean && rm -rf /var/lib/apt/lists/*

RUN groupadd --system kasa-agent \
 && useradd --system --gid kasa-agent --home-dir /var/lib/kasa-agent --shell /usr/sbin/nologin kasa-agent \
 && install -d -o kasa-agent -g kasa-agent /var/lib/kasa-agent

WORKDIR /opt/kasa-agent/app
COPY requirements.txt ./
RUN pip install -r requirements.txt
COPY kasa_agent/ ./kasa_agent/
ARG REVISION=unknown
RUN echo "$REVISION" > REVISION

USER kasa-agent
VOLUME ["/var/lib/kasa-agent"]
EXPOSE 8765
HEALTHCHECK --interval=60s --timeout=15s --start-period=2m --retries=5 \
  CMD ["python", "-m", "kasa_agent.health"]
CMD ["python", "-m", "kasa_agent"]
