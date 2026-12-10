# REA has a Node 22.19+/24.11+ runtime requirement; Debian Trixie ships Node 20.
# Install the published version in an isolated, build-time-only Node stage.
FROM node:lts-bookworm-slim AS rea-cli
RUN npm install --global --prefix /opt/rea --no-audit --no-fund rea-agents@latest \
 && /opt/rea/bin/rea --version

# Prebuilt Linux RE toolbox: analysis tools run in a *container*, not a VM.
FROM debian:trixie-slim AS base
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl git file binutils gdb strace ltrace \
    build-essential clang lldb cmake ninja-build pkg-config \
    python3 python3-venv python3-pip default-jdk-headless \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /workspace
CMD ["/bin/sh"]
# Provide Debian Wine as a stable comparison baseline, including its
# user-facing launcher (wine64 alone does not install /usr/bin/wine).
FROM base AS wine
RUN apt-get update && apt-get install -y --no-install-recommends \
    wine wine64 mingw-w64 fonts-wine gnupg \
 && rm -rf /var/lib/apt/lists/*

# WineHQ Staging is an actual independent Wine distribution, not a renamed
# Debian Wine binary. Keep the Debian /usr/bin/wine as the reference engine.
# WineHQ's signed Debian Trixie repo supplies /opt/wine-staging/bin/wine.
# Both x64 and i386 payloads are required for the official staging launcher.
# The known long-lived WineHQ key fingerprint is verified before apt uses it.
ARG WINEHQ_KEY_FINGERPRINT=D43F640145369C51D786DDEA76F1A20FF987672F
RUN set -eu; \
    dpkg --add-architecture i386; \
    install -d -m 0755 /etc/apt/keyrings; \
    curl --fail --location --retry 3 --proto '=https' \
      https://dl.winehq.org/wine-builds/winehq.key \
      --output /etc/apt/keyrings/winehq-archive.asc; \
    actual="$(gpg --batch --show-keys --with-colons \
      /etc/apt/keyrings/winehq-archive.asc | awk -F: '$1=="fpr" {print $10; exit}')"; \
    test "$actual" = "$WINEHQ_KEY_FINGERPRINT"; \
    printf '%s\n' \
      'Types: deb' \
      'URIs: https://dl.winehq.org/wine-builds/debian' \
      'Suites: trixie' \
      'Components: main' \
      'Architectures: amd64 i386' \
      'Signed-By: /etc/apt/keyrings/winehq-archive.asc' \
      > /etc/apt/sources.list.d/kitt-winehq-staging.sources; \
    apt-get update; \
    # Wine-Staging's launcher belongs to the complete signed package set,
    # not to the amd64 payload installed on its own.
    apt-get install -y --no-install-recommends \
      wine-staging wine-staging-amd64 wine-staging-i386:i386; \
    rm -rf /var/lib/apt/lists/*; \
    test -x /usr/bin/wine; \
    test -x /usr/lib/wine/wine64; \
    test -x /opt/wine-staging/bin/wine; \
    ln -s /usr/lib/wine/wine64 /usr/local/bin/wine64; \
    ln -s /opt/wine-staging/bin/wine /usr/local/bin/wine-staging; \
    install -d -m 0755 /usr/share/kitt; \
    dpkg-query -W -f='${Package}=${Version}\n' \
      wine wine64 wine-staging wine-staging-amd64 wine-staging-i386:i386 \
      > /usr/share/kitt/re-wine-packages.lock; \
    wine --version; \
    wine64 --version; \
    wine-staging --version
CMD ["/bin/sh"]
FROM wine AS full
# General-purpose RE toolbox: Wine + Wine-Staging + REA, without Frida or Ghidra.
COPY --from=rea-cli /usr/local/bin/node /usr/local/bin/node
COPY --from=rea-cli /opt/rea /opt/rea
ENV PATH="/opt/rea/bin:$PATH"
RUN wine --version && wine64 --version && wine-staging --version \
 && test -s /usr/share/kitt/re-wine-packages.lock \
 && node --version && rea --version
CMD ["/bin/sh"]

# Dedicated static analyzer. No Wine, Frida, REA, or guest OS virtualization.
FROM eclipse-temurin:latest AS ghidra
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl jq unzip \
 && rm -rf /var/lib/apt/lists/*
# Resolve the current official release and require its published SHA-256 digest.
RUN curl --fail --location --retry 3 --max-time 120 --max-filesize 2097152 --proto '=https' --proto-redir '=https' \
    https://api.github.com/repos/NationalSecurityAgency/ghidra/releases/latest \
    --output /tmp/ghidra-release.json \
 && jq -er '[.assets[] | select(.name | test("^ghidra_[0-9.]+_PUBLIC_[0-9]+[.]zip$"))] \
    | if length == 1 then .[0] else error("Expected one Ghidra archive") end \
    | select(.browser_download_url | test("^https://github.com/NationalSecurityAgency/ghidra/releases/download/[^/]+/ghidra_[0-9.]+_PUBLIC_[0-9]+[.]zip$")) \
    | select(.digest | test("^sha256:[0-9a-f]{64}$")) \
    | [.browser_download_url, (.digest | ltrimstr("sha256:"))] | @tsv' \
    /tmp/ghidra-release.json > /tmp/ghidra-asset \
 && read -r url digest < /tmp/ghidra-asset \
 && curl --fail --location --retry 3 --max-time 900 --max-filesize 2147483648 --proto '=https' --proto-redir '=https' \
    "$url" --output /tmp/ghidra.zip \
 && echo "$digest  /tmp/ghidra.zip" | sha256sum --check - \
 && unzip -q /tmp/ghidra.zip -d /opt \
 && set -- /opt/ghidra_*_PUBLIC \
 && test "$#" -eq 1 && test -d "$1" \
 && ln -s "$1" /opt/ghidra \
 && install -d /usr/share/kitt \
 && cp /tmp/ghidra-asset /usr/share/kitt/ghidra-source.tsv \
 && rm /tmp/ghidra.zip /tmp/ghidra-release.json /tmp/ghidra-asset \
 && test -x /opt/ghidra/support/analyzeHeadless
ENV GHIDRA_HOME=/opt/ghidra
ENV GHIDRA_INSTALL_DIR=/opt/ghidra
ENV PATH="/opt/ghidra/support:$PATH"
WORKDIR /workspace
CMD ["/bin/sh"]

# Dedicated Frida instrumentor. Ptrace is opt-in at job launch, not at build.
FROM python:3-slim-trixie AS frida
RUN python -m venv /opt/frida \
 && /opt/frida/bin/pip install --no-cache-dir \
    frida frida-tools \
 && /opt/frida/bin/python -c 'import frida; print(frida.__version__)'
ENV PATH="/opt/frida/bin:$PATH"
WORKDIR /workspace
CMD ["/bin/sh"]
