FROM node:22-bookworm-slim AS node
FROM python:3.12-slim-bookworm
COPY --from=node /usr/local/bin/node /usr/local/bin/node
WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
RUN --mount=type=secret,id=ca,target=/etc/ssl/certs/ca-certificates.crt pip install --no-cache-dir . && node --version
COPY --chown=10001:10001 dobby ./dobby
COPY --chown=10001:10001 config/pricing.yaml ./config/
COPY --chown=10001:10001 deploy ./deploy
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/home/jarvis
USER 10001:10001
HEALTHCHECK --interval=5m --timeout=30s --start-period=30s --retries=3 CMD ["jarvis-daemon", "--doctor"]
ENTRYPOINT ["jarvis-daemon"]
CMD ["--cloud"]
