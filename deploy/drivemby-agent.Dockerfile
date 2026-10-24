# Agent 0.3.5, Alpine 3.20.10. This manifest is the currently deployed upstream image.
ARG AGENT_BASE_IMAGE=registry.cn-hangzhou.aliyuncs.com/inch-studio/drivemby-agent@sha256:0574b7fc51bc131e793b87952a7b259e19412e7b1b71b5b29d3eff837bd6731a
FROM ${AGENT_BASE_IMAGE}

USER 0:0
RUN . /etc/os-release \
    && test "$ID" = alpine \
    && test "$VERSION_ID" = 3.20.10 \
    && apk add --no-cache iptables=1.8.10-r3 setpriv=2.40.1-r1 \
    && test -x /sbin/iptables-nft \
    && /usr/bin/setpriv --help | grep -q -- --bounding-set

COPY deploy/agent-network-init.sh /usr/local/sbin/agent-network-init.sh
RUN chmod 0555 /usr/local/sbin/agent-network-init.sh

ENTRYPOINT ["/usr/local/sbin/agent-network-init.sh"]
