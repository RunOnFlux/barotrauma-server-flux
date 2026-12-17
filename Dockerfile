# Barotrauma dedicated server image for Flux.
#
# Written from scratch, in the family of runonflux/corekeeper-server-flux. The game's native Linux
# server (Steam app 1026340, anonymous), installed and updated with SteamCMD on every start, under a
# supervisor that writes the server's settings from the environment and the hub's panel, keeps the
# settings, permissions, bans, campaigns and mods on the data volume, follows game updates,
# restarts daily if asked, keeps backups, and gives the hub a JSON status, the settings, the
# campaigns, the permissions and bans and the mods. See README.md.
# The base. CI builds it pinned to the digest it resolved and records that digest in the
# org.opencontainers.image.base.digest label, which the scheduled check compares against
# (.github/ci/needs-rebuild.sh).
ARG BASE_IMAGE=steamcmd/steamcmd:ubuntu-24
FROM ${BASE_IMAGE}

ARG DEBIAN_FRONTEND=noninteractive
ARG FLUX_IMAGE_VERSION=dev

# No display, no GPU: the server is a headless .NET program that ships its own runtime and runs on
# the stock SteamCMD base (measured, 2026-12-17). python3, NOT python3-minimal: fluxbt.py needs
# json, zipfile, tarfile and xml.
RUN apt-get update -y && \
    apt-get upgrade -y --no-install-recommends && \
    apt-get install -y --no-install-recommends \
        ca-certificates curl procps tzdata python3 && \
    apt-get clean && rm -rf /var/lib/apt/lists/*

COPY scripts/flux-lib.sh scripts/flux-entrypoint.sh scripts/fluxbt.py /opt/flux/
RUN chmod 0755 /opt/flux/*.sh /opt/flux/fluxbt.py && \
    ln -s /opt/flux/fluxbt.py /usr/local/bin/flux-bt

# SteamCMD's self-update, done once here instead of on every container start; the weekly
# rebuild keeps it current.
RUN steamcmd +quit >/dev/null 2>&1; test -d /root/.local/share/Steam

ENV FLUX_IMAGE_VERSION=${FLUX_IMAGE_VERSION}

VOLUME ["/mnt/barotrauma/server", "/mnt/barotrauma/data"]

# The game port (Lidgren, UDP) and the Steam query port the server uses next to it when it is
# listed publicly.
EXPOSE 27015/udp 27016/udp

# The first start downloads about 130 MB. FluxOS does not act on health; this is for anyone
# running the image by hand.
HEALTHCHECK --interval=60s --timeout=10s --start-period=10m --retries=3 \
    CMD pgrep -f "^\./DedicatedServer" >/dev/null || exit 1

ENTRYPOINT []
CMD ["/opt/flux/flux-entrypoint.sh"]
