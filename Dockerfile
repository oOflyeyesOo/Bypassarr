# syntax=docker/dockerfile:1
FROM rust:slim-bookworm AS builder

ENV HOME=/home/bypassarr \
    XDG_CACHE_HOME=/home/bypassarr/.cache

WORKDIR /src

RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt,sharing=locked \
    apt-get update \
    && apt-get install -y --no-install-recommends pkg-config ca-certificates

COPY Cargo.toml ./
COPY vendor ./vendor
COPY src ./src

RUN --mount=type=cache,target=/usr/local/cargo/registry \
    --mount=type=cache,target=/src/target \
    cargo build --release \
    && cp /src/target/release/bypassarr-rs /usr/local/bin/bypassarr-rs

# Fetch Camoufox using the Rust binary itself (no Python, no Node.js),
# then strip non-Linux font packs, Iosevka variants, uBlock addon, and ML libs.
RUN mkdir -p /home/bypassarr/.cache \
    && (/usr/local/bin/bypassarr-rs --fetch || /usr/local/bin/bypassarr-rs --fetch || /usr/local/bin/bypassarr-rs --fetch) \
    && find /home/bypassarr/.cache \( \( -type d \( -name 'M' -o -name 'W' -o -name 'MW' \) -path '*/fonts/*' \) -o \( -type d -name 'UBO' -path '*/addons/*' \) \) -print0 | xargs -0 -r rm -rf \
    && find /home/bypassarr/.cache -type f \( -name '*Iosevka*.ttf' -o -name 'libonnxruntime.so' -o -name 'libmozinference.so' \) -delete \
    && chmod -R a+rX,go-w /home/bypassarr/.cache

FROM debian:bookworm-slim AS runtime
LABEL org.opencontainers.image.source="https://github.com/oOflyeyesOo/Bypassarr"

ENV HOME=/home/bypassarr \
    XDG_CACHE_HOME=/home/bypassarr/.cache \
    PORT=8191

# Bookworm avoids trixie's 192 MB libLLVM19/libgallium/libz3 dependency chain.
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt,sharing=locked \
    apt-get update \
    && apt-get install -y --no-install-recommends \
        dumb-init ca-certificates \
        libdbus-glib-1-2 libnss3 libnspr4 libxt6 libx11-xcb1 \
        libatk1.0-0 libatk-bridge2.0-0 libgbm1 libasound2 \
        libxcomposite1 libxdamage1 libxfixes3 libxi6 libxrandr2 \
        libdrm2 libcups2 libcairo2 libpango-1.0-0 \
        libgtk-3-0 libgdk-pixbuf-2.0-0 libcairo-gobject2 libpangocairo-1.0-0 libxcursor1 \
    && rm -rf /usr/share/icons/Adwaita \
    && rm -rf /usr/share/doc/* /usr/share/man/* /usr/share/info/* \
    && find /usr/share/locale -mindepth 1 -maxdepth 1 ! -name 'en' ! -name 'en_US*' -exec rm -rf {} + \
    && useradd --create-home --shell /usr/sbin/nologin bypassarr \
    && mkdir -p /home/bypassarr/.cache \
    && chown -R bypassarr:bypassarr /home/bypassarr

COPY --from=builder /usr/local/bin/bypassarr-rs /usr/local/bin/bypassarr-rs
COPY --from=builder --chown=bypassarr:bypassarr /home/bypassarr/.cache /home/bypassarr/.cache

USER bypassarr
EXPOSE 8191

ENTRYPOINT ["/usr/bin/dumb-init", "--single-child", "--"]
CMD ["/usr/local/bin/bypassarr-rs"]
