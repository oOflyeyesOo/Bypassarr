# syntax=docker/dockerfile:1
FROM python:3.13-slim-trixie AS runtime
LABEL org.opencontainers.image.source="https://github.com/oOflyeyesOo/Bypassarr"

# Install dependencies and create flaresolverr user
# You can test Chromium running this command inside the container:
#    xvfb-run -s "-screen 0 1600x1200x24" chromium --no-sandbox
WORKDIR /app

# TARGETARCH is provided automatically by Docker buildx (amd64 / arm64).
ARG TARGETARCH

RUN apt-get update \
    && apt-get install -y --no-install-recommends xvfb xdotool dumb-init \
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
    # gnupg was only needed to trust the Chrome repo at build time.
    && apt-get purge -y --auto-remove gnupg \
    # Drop what challenge solving never uses: non-English locale packs,
    # the DRM module, the optimization-guide model and the GTK icon
    # theme (~130 MB together).
    && if [ -d /opt/google/chrome ]; then \
         find /opt/google/chrome/locales -name '*.pak' ! -name 'en-US.pak' -delete \
         && rm -rf /opt/google/chrome/WidevineCdm \
         && rm -f /opt/google/chrome/liboptimization_guide_internal.so \
                  /opt/google/chrome/libLiteRtWebGpuAccelerator.so \
                  /opt/google/chrome/chrome-management-service \
                  /opt/google/chrome/chrome_200_percent.pak \
                  /opt/google/chrome/product_logo_*.png; \
       fi \
    && rm -rf /usr/share/icons/Adwaita \
    && rm -rf /usr/share/doc/* /usr/share/man/* /usr/share/info/* \
    && find /usr/share/locale -mindepth 1 -maxdepth 1 ! -name 'en' ! -name 'en_US*' -exec rm -rf {} + \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --shell /usr/sbin/nologin flaresolverr \
    # Create config dir
    && mkdir /config \
    && chown flaresolverr:flaresolverr /config

# Install Python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && pip check \
    # pip is a build-time tool only; drop it from the runtime image.
    && rm -rf /usr/local/lib/python3.13/site-packages/pip \
              /usr/local/lib/python3.13/site-packages/pip-*.dist-info \
              /usr/local/bin/pip /usr/local/bin/pip3 /usr/local/bin/pip3.13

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
ENTRYPOINT ["/usr/bin/dumb-init", "--single-child", "--"]

CMD ["/usr/local/bin/python", "-u", "/app/flaresolverr.py"]
