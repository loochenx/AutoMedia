# Inherit the published normal image, including its exact layers and revision.
ARG MEDIAAUTO_RUNTIME_IMAGE
FROM ${MEDIAAUTO_RUNTIME_IMAGE}
LABEL io.mediaauto.role="hold"
ENV MEDIAAUTO_DISABLE_WORKER=true \
    MEDIAAUTO_ASSET_DELIVERY_HOLD=true \
    MEDIAAUTO_PLAYER_SUBSCRIPTIONS_HOLD=true
