FROM rust:slim-trixie AS builder
WORKDIR /build
COPY Cargo.toml Cargo.lock ./
COPY src ./src
RUN --mount=type=cache,target=/usr/local/cargo/registry \
    --mount=type=cache,target=/build/target \
    cargo test --locked && cargo build --locked --release && cp target/release/bypassarr-rs-chrome /usr/local/bin/

FROM debian:trixie-slim AS chrome
ARG TARGETARCH
RUN apt-get update && apt-get install -y --no-install-recommends dumb-init ca-certificates curl gnupg \
    && if [ "$TARGETARCH" = amd64 ]; then \
        curl -fsSL --retry 3 https://dl.google.com/linux/linux_signing_key.pub -o /tmp/chrome.asc \
        && gpg --dearmor -o /usr/share/keyrings/google-chrome.gpg /tmp/chrome.asc \
        && echo "deb [arch=amd64 signed-by=/usr/share/keyrings/google-chrome.gpg] https://dl.google.com/linux/chrome/deb/ stable main" > /etc/apt/sources.list.d/google-chrome.list \
        && apt-get update && apt-get install -y --no-install-recommends google-chrome-stable \
        && ln -s /opt/google/chrome/chrome /usr/local/bin/browser; \
    else apt-get install -y --no-install-recommends chromium && ln -s /usr/bin/chromium /usr/local/bin/browser; fi \
    && apt-get purge -y --auto-remove gnupg && rm -rf /var/lib/apt/lists/* /tmp/chrome.asc \
    && useradd --create-home --shell /usr/sbin/nologin renderer
ENV CHROME_BIN=/usr/local/bin/browser HOME=/home/renderer PORT=8191
USER renderer
EXPOSE 8191
HEALTHCHECK --interval=30s --timeout=4s --start-period=10s CMD curl -fsS http://127.0.0.1:${PORT}/health || exit 1
ENTRYPOINT ["/usr/bin/dumb-init","--single-child","--"]
CMD ["/usr/local/bin/bypassarr-rs-chrome"]

FROM chrome AS runtime
COPY --from=builder /usr/local/bin/bypassarr-rs-chrome /usr/local/bin/
