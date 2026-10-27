ARG MEDIAAUTO_RUNTIME_IMAGE
FROM ${MEDIAAUTO_RUNTIME_IMAGE}
LABEL io.mediaauto.role="relay"
USER 0:0
ARG DEBIAN_MIRROR=https://deb.debian.org
RUN sed -i "s|http://deb.debian.org|${DEBIAN_MIRROR}|g" /etc/apt/sources.list.d/debian.sources \
    && apt-get update \
    && apt-get install -y --no-install-recommends iptables iproute2 \
    && rm -rf /var/lib/apt/lists/* \
    && test -x /usr/sbin/iptables-nft \
    && /usr/bin/setpriv --help | grep -q -- --bounding-set
COPY --chmod=0555 deploy/relay-network-init.sh /usr/local/sbin/mediaauto-relay-init.sh
COPY --chown=1000:1001 app/services/drivemby_size_relay.py /app/app/services/drivemby_size_relay.py
COPY --chown=1000:1001 app/services/video_size_publication.py /app/app/services/video_size_publication.py
# Both modules are pure reads: do not import MediaAuto config/runtime.
COPY --chown=1000:1001 app/contracts/strm.py /app/app/contracts/strm.py
COPY --chown=1000:1001 app/services/filesystem_catalog/reader.py /app/app/services/filesystem_catalog/reader.py
HEALTHCHECK NONE
ENTRYPOINT ["/usr/local/sbin/mediaauto-relay-init.sh", "python", "-m", "app.services.drivemby_size_relay"]
