# Package mirror overrides for internal builds. `docker build .` without arguments is unchanged.
#   docker build --build-arg APK_REPO=https://mirror.example.com/alpine \
#                --build-arg PIP_INDEX_URL=https://mirror.example.com/api/pypi/group/simple .
FROM telegraf:1.40.4-alpine@sha256:cf86d98a43dc341ef551f0ed9e7d0e77363ef8be1de2fb6de4fb4103fb415da1
ARG APK_REPO=""
ARG PIP_INDEX_URL=https://pypi.org/simple

ENV RABBITMQ_MONITORING_HOME=/opt/rabbitmq-monitoring \
    MONITORING_LOGS=/tmp/monitoring/logs \
    USER_UID=1000

RUN set -eu; \
    if [ -n "$APK_REPO" ]; then \
      alpine_release="$(cat /etc/alpine-release)"; \
      apk_mirror="${APK_REPO%/}/v${alpine_release%.*}"; \
      printf '%s\n' "$apk_mirror/main" "$apk_mirror/community" > /etc/apk/repositories; \
    fi

RUN mkdir -p ${RABBITMQ_MONITORING_HOME}

COPY config/requirements.txt ${RABBITMQ_MONITORING_HOME}/requirements.txt
COPY exec-scripts/ ${RABBITMQ_MONITORING_HOME}/exec-scripts/
COPY telegraf.conf /etc/telegraf/telegraf.conf

# Avoiding vulnerabilities
RUN set -x \
    && apk add --upgrade --no-cache apk-tools

RUN set -x \
    && apk add --upgrade --no-cache bash shadow python3 python3-dev vim rsync ttyd build-base

RUN set -x \
    && apk add --upgrade --no-cache openssl-dev cyrus-sasl-dev lz4-dev zlib-dev libsasl

RUN rm -f /usr/lib/python3*/EXTERNALLY-MANAGED

# Install misc tools
RUN set -x \
    && apk add --upgrade --no-cache curl tini python3 apk-tools \
    && python3 -m ensurepip \
    && rm -r /usr/lib/python*/ensurepip \
    && pip3 install --no-cache-dir --upgrade pip "setuptools==80.10.1" "jaraco.context>=6.1.0" \
    && pip3 install --no-cache-dir -r ${RABBITMQ_MONITORING_HOME}/requirements.txt \
    && chmod -R 777 ${RABBITMQ_MONITORING_HOME}/exec-scripts

# Upgrade all tools to avoid vulnerabilities
RUN set -x && apk upgrade --no-cache --available

WORKDIR ${RABBITMQ_MONITORING_HOME}

USER ${USER_UID}

ENTRYPOINT ["/sbin/tini", "--", "/entrypoint.sh", "telegraf"]
