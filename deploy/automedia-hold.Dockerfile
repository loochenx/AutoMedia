# check=skip=InvalidDefaultArgInFrom

# The build supplies the verified runtime image through this required argument.
# Inherit the published normal image, including its exact layers and revision.
ARG AUTOMEDIA_RUNTIME_IMAGE
FROM ${AUTOMEDIA_RUNTIME_IMAGE}
LABEL io.automedia.role="hold"
ENV AUTOMEDIA_CODE_DISABLED=true AUTOMEDIA_DISABLE_WORKER=true \
    AUTOMEDIA_ASSET_DELIVERY_HOLD=true \
    AUTOMEDIA_PLAYER_SUBSCRIPTIONS_HOLD=true
