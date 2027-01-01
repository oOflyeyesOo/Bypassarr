# syntax=docker/dockerfile:1
FROM python:3.13-slim-trixie AS builder

ARG TARGETARCH
RUN test "${TARGETARCH:-amd64}" = "amd64" \
    || (echo "Bypassarr Camoufox image supports amd64 only" >&2; exit 1)

ENV PYTHONDONTWRITEBYTECODE=1 \
    HOME=/home/flaresolverr \
    XDG_CACHE_HOME=/home/flaresolverr/.cache

WORKDIR /build

RUN --mount=type=bind,source=requirements.txt,target=/tmp/requirements.txt \
    --mount=type=cache,target=/root/.cache/pip \
    pip install --no-compile -r /tmp/requirements.txt && pip check \
    && SP=/usr/local/lib/python3.13/site-packages \
    && rm -rf "$SP"/pip "$SP"/pip-*.dist-info \
              /usr/local/bin/pip /usr/local/bin/pip3 /usr/local/bin/pip3.13 \
              "$SP"/numpy/*/tests "$SP"/numpy/testing "$SP"/numpy/f2py \
              "$SP"/playwright/driver/package/lib/vite \
              "$SP"/playwright/driver/package/lib/tools \
              "$SP"/playwright/driver/package/types \
              "$SP"/camoucore/camouwolf \
              "$SP"/greenlet/tests \
    && find "$SP/numpy" -type f \( -name '*.pyi' -o -name '*.pxd' -o -name '*.h' \) -delete \
    && find "$SP" -type d -name '__pycache__' -exec rm -rf {} +

# Fetch the pinned Camoucat Firefox build, GeoIP DB (kept for proxied GEOIP=true),
# and fpgen model in the builder stage. Drop non-Linux font packs (M/W/MW: ~1.18 GB),
# Iosevka font variants inside LMW (~514 MB), unused uBlock Origin addon (80 MB),
# non-linked on-device ML libs (libonnxruntime/libmozinference: ~17 MB), and CLI-only
# Python deps after fetch completes.
RUN (python -m camoucat fetch || python -m camoucat fetch || python -m camoucat fetch) \
    && BDIR="$(echo /home/flaresolverr/.cache/camoucat/browsers/official/*)" \
    && rm -rf "$BDIR/fonts/M" "$BDIR/fonts/W" "$BDIR/fonts/MW" "$BDIR/addons/UBO" \
    && rm -f "$BDIR/fonts/LMW/"*Iosevka*.ttf \
             "$BDIR/libonnxruntime.so" "$BDIR/libmozinference.so" \
    && test ! -d "$BDIR/fonts/M" \
    && SP=/usr/local/lib/python3.13/site-packages \
    && rm -rf "$SP"/pygments "$SP"/wcwidth "$SP"/blessed "$SP"/jinxed \
              "$SP"/inquirer "$SP"/runs "$SP"/editor "$SP"/xmod \
              "$SP"/readchar "$SP"/markdown_it "$SP"/mdurl \
    && chmod -R a+rX,go-w /home/flaresolverr/.cache "$SP/fpgen/data"

ARG FIREFOX_WINDOW_REUSE=false
RUN --mount=type=bind,source=src/build_window_adapter.py,target=/tmp/window_adapter.py \
    if [ "$FIREFOX_WINDOW_REUSE" = true ]; then python /tmp/window_adapter.py; fi

FROM python:3.13-slim-trixie AS runtime
LABEL org.opencontainers.image.source="https://github.com/oOflyeyesOo/Bypassarr"

ARG TARGETARCH
RUN test "${TARGETARCH:-amd64}" = "amd64" \
    || (echo "Bypassarr Camoufox image supports amd64 only" >&2; exit 1)

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    HOME=/home/flaresolverr \
    XDG_CACHE_HOME=/home/flaresolverr/.cache

# Minimal runtime libraries for headless Camoucat (no curl, no fonts-liberation —
# Camoucat's generated fonts.conf locks fontconfig to its bundled fonts only).
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt,sharing=locked \
    apt-get update \
    && apt-get install -y --no-install-recommends \
        dumb-init ca-certificates \
        libdbus-glib-1-2 libnss3 libnspr4 libxt6 libx11-xcb1 \
        libatk1.0-0t64 libatk-bridge2.0-0t64 libgbm1 libasound2t64 \
        libxcomposite1 libxdamage1 libxfixes3 libxi6 libxrandr2 \
        libdrm2 libcups2t64 libcairo2 libpango-1.0-0 \
        libgtk-3-0t64 libgdk-pixbuf-2.0-0 libcairo-gobject2 libpangocairo-1.0-0 libxcursor1 \
    && rm -rf /usr/share/icons/Adwaita \
    && rm -rf /usr/share/doc/* /usr/share/man/* /usr/share/info/* \
    && find /usr/share/locale -mindepth 1 -maxdepth 1 ! -name 'en' ! -name 'en_US*' -exec rm -rf {} + \
    && useradd --create-home --shell /usr/sbin/nologin flaresolverr \
    && mkdir -p /config /home/flaresolverr/.local /home/flaresolverr/.bypassarr \
    && chown -R flaresolverr:flaresolverr /config /home/flaresolverr/.local /home/flaresolverr/.bypassarr

COPY --link --from=builder /usr/local/lib/python3.13/site-packages /usr/local/lib/python3.13/site-packages
COPY --link --from=builder /home/flaresolverr/.cache/camoucat /home/flaresolverr/.cache/camoucat
COPY --link --from=builder /home/flaresolverr/.cache/camoucore /home/flaresolverr/.cache/camoucore
RUN mkdir -p /home/flaresolverr/.cache/camoucat/fontconfig /home/flaresolverr/.camoucat \
    && chown flaresolverr:flaresolverr /home/flaresolverr /home/flaresolverr/.cache \
        /home/flaresolverr/.cache/camoucat /home/flaresolverr/.cache/camoucore \
        /home/flaresolverr/.cache/camoucat/fontconfig /home/flaresolverr/.camoucat
ARG FIREFOX_WINDOW_REUSE=false
RUN if [ "$FIREFOX_WINDOW_REUSE" = true ]; then touch /app/.window-adapter; fi
COPY --link src .
COPY --link package.json ../
RUN SP=/usr/local/lib/python3.13/site-packages \
    && python -m compileall -q /app "$SP/camoucat" "$SP/camoucore" "$SP/fpgen" "$SP/playwright" "$SP/numpy" || true

USER flaresolverr

EXPOSE 8191
EXPOSE 8192

# Container healthcheck — stdlib urllib avoids shipping curl.
HEALTHCHECK --interval=30s --timeout=10s --start-period=40s --retries=3 \
    CMD python -c "import os,urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\",\"8191\")}/health', timeout=5).read()" || exit 1

# dumb-init avoids zombie browser processes
ENTRYPOINT ["/usr/bin/dumb-init", "--single-child", "--"]

CMD ["/usr/local/bin/python", "-u", "/app/flaresolverr.py"]
