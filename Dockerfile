# Build: docker build --pull --build-arg PATCHED_AT=$(date +%s) --build-arg REVISION=$(git rev-parse HEAD) -t kasa .
# Run:   docker run -d --name kasa --restart unless-stopped \
#     --env-file agent.env \
#     -v kasa-data:/var/lib/kasa \
#     -p 8765:8765 \
#     kasa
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

RUN groupadd --system kasa \
 && useradd --system --gid kasa --home-dir /var/lib/kasa --shell /usr/sbin/nologin kasa \
 && install -d -o kasa -g kasa /var/lib/kasa

WORKDIR /opt/kasa/app
COPY requirements.txt ./
RUN pip install -r requirements.txt
COPY kasa_watch/ ./kasa_watch/
ARG REVISION=unknown
RUN echo "$REVISION" > REVISION

USER kasa
VOLUME ["/var/lib/kasa"]
EXPOSE 8765
HEALTHCHECK --interval=60s --timeout=15s --start-period=2m --retries=5 \
  CMD ["python", "-m", "kasa_watch.health"]
CMD ["python", "-m", "kasa_watch"]
