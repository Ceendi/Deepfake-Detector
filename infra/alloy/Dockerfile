FROM grafana/alloy:v1.22.0@sha256:9acc2529bc1edb7f5b2bd801dd8334ebc80c158e3a9e5526ecd7c9a273d43189
USER root
# Patch CVE-2026-84782 while the upstream image still ships the old OpenSSL.
RUN apt-get update \
    && apt-get install -y --no-install-recommends --only-upgrade libssl3t64 openssl \
    && dpkg --compare-versions "$(dpkg-query -W -f='${Version}' libssl3t64)" ge 3.0.13-0ubuntu3.16 \
    && dpkg --compare-versions "$(dpkg-query -W -f='${Version}' openssl)" ge 3.0.13-0ubuntu3.16 \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /var/lib/alloy/data \
    && chown -R 65534:65534 /var/lib/alloy

USER 65534:65534
