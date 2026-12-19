ARG BUILD_FROM
FROM ${BUILD_FROM}

ARG BUILD_ARCH
ARG TAILSCALE_VERSION=1.104.7

RUN apk add --no-cache python3 py3-pip ca-certificates tzdata \
    && python3 -m venv /opt/venv

# Official static Tailscale binaries (Home Assistant arch -> Tailscale arch)
RUN apk add --no-cache --virtual .ts-fetch curl \
    && case "${BUILD_ARCH}" in \
         amd64) TS_ARCH=amd64 ;; aarch64) TS_ARCH=arm64 ;; armv7) TS_ARCH=arm ;; \
         *) echo "architettura non supportata: ${BUILD_ARCH}" && exit 1 ;; \
       esac \
    && curl -fsSL "https://pkgs.tailscale.com/stable/tailscale_${TAILSCALE_VERSION}_${TS_ARCH}.tgz" \
       | tar -xz -C /tmp \
    && install -m 0755 "/tmp/tailscale_${TAILSCALE_VERSION}_${TS_ARCH}/tailscale" /usr/bin/tailscale \
    && install -m 0755 "/tmp/tailscale_${TAILSCALE_VERSION}_${TS_ARCH}/tailscaled" /usr/bin/tailscaled \
    && rm -rf /tmp/tailscale_* \
    && apk del .ts-fetch

COPY requirements.txt requirements-direct.txt /app/
RUN /opt/venv/bin/pip install --no-cache-dir -r /app/requirements.txt
# Direct Garmin access (rename activities, courses): curl_cffi has no musl wheel for armv7
RUN if [ "${BUILD_ARCH}" != "armv7" ]; then \
        /opt/venv/bin/pip install --no-cache-dir -r /app/requirements-direct.txt; \
    fi

COPY server.py history.py garmin_direct.py routing.py strava.py /app/
COPY run.sh /run.sh
RUN chmod a+x /run.sh

CMD [ "/run.sh" ]
