FROM node:22-bookworm-slim AS node
FROM python:3.12-slim-bookworm
COPY --from=node /usr/local/bin/node /usr/local/bin/node
WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
RUN --mount=type=secret,id=ca,target=/etc/ssl/certs/ca-certificates.crt pip install --no-cache-dir . && node --version
COPY --chown=10001:10001 dobby ./dobby
COPY --chown=10001:10001 config/pricing.yaml ./config/
ENV PYTHONUNBUFFERED=1 HOME=/home/jarvis
USER 10001:10001
ENTRYPOINT ["jarvis-daemon"]
CMD ["--cloud"]
