# syntax=docker/dockerfile:1
FROM python:3.13-slim-bookworm AS runtime
LABEL org.opencontainers.image.source="https://github.com/oOflyeyesOo/Bypassarr"

# Install dependencies and create flaresolverr user
# You can test Chromium running this command inside the container:
#    xvfb-run -s "-screen 0 1600x1200x24" chromium --no-sandbox
WORKDIR /app

# TARGETARCH is provided automatically by Docker buildx (amd64 / arm64).
ARG TARGETARCH

RUN apt-get update \
    && apt-get install -y --no-install-recommends xvfb dumb-init \
        procps curl xauth gnupg ca-certificates \
    # Browser: real Google Chrome on amd64 for the freshest fingerprint;
    # Debian chromium on arm64 (Google ships no official arm64 Chrome).
    && if [ "$TARGETARCH" = "amd64" ]; then \
         curl -fsSL --retry 3 https://dl.google.com/linux/linux_signing_key.pub -o /tmp/chrome.asc \
         && gpg --dearmor -o /usr/share/keyrings/google-chrome.gpg /tmp/chrome.asc \
         && rm /tmp/chrome.asc \
         && echo "deb [arch=amd64 signed-by=/usr/share/keyrings/google-chrome.gpg] https://dl.google.com/linux/chrome/deb/ stable main" > /etc/apt/sources.list.d/google-chrome.list \
         && apt-get update \
         && apt-get install -y --no-install-recommends google-chrome-stable; \
       else \
         apt-get install -y --no-install-recommends chromium chromium-common; \
       fi \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --shell /usr/sbin/nologin flaresolverr \
    # Create config dir
    && mkdir /config \
    && chown flaresolverr:flaresolverr /config

# Install Python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && pip check

USER flaresolverr

COPY src .
COPY package.json ../

EXPOSE 8191
EXPOSE 8192

# Container healthcheck — the /health endpoint is cheap and trace-free.
# start-period gives the browser time to launch on first boot.
HEALTHCHECK --interval=30s --timeout=10s --start-period=40s --retries=3 \
    CMD curl -fsS "http://localhost:${PORT:-8191}/health" || exit 1

# dumb-init avoids zombie chromium processes
ENTRYPOINT ["/usr/bin/dumb-init", "--"]

CMD ["/usr/local/bin/python", "-u", "/app/flaresolverr.py"]
