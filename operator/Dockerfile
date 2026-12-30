# Package mirror overrides for internal builds. `docker build .` without arguments is unchanged.
#   docker build --build-arg APK_REPO=https://mirror.example.com/alpine \
#                --build-arg PIP_INDEX_URL=https://mirror.example.com/api/pypi/group/simple .
FROM python:3.10.22-alpine3.24

ARG APK_REPO=""
ARG PIP_INDEX_URL=https://pypi.org/simple

ENV WORKDIR=/opt/operator/ \
    USER_UID=1000 \
    USER_NAME=rabbitmq-operator

COPY build/requirements.txt requirements.txt
COPY src/handler.py ${WORKDIR}
COPY src/upgrade_path.py ${WORKDIR}
COPY src/upgrade_gate.py ${WORKDIR}
COPY src/pvc_resize.py ${WORKDIR}
COPY src/rabbitconstants.py ${WORKDIR}
COPY src/rabbit_helper.py ${WORKDIR}
COPY src/backup_helper.py ${WORKDIR}
COPY src/exceptions.py ${WORKDIR}
COPY src/velero_delete_pods_rmqlocal.py ${WORKDIR}
COPY rabbitmq.properties ${WORKDIR}rabbitmq.properties
COPY build/user_setup /usr/local/bin
COPY build/entrypoint /usr/local/bin

RUN set -eu; \
    if [ -n "$APK_REPO" ]; then \
      alpine_release="$(cat /etc/alpine-release)"; \
      apk_mirror="${APK_REPO%/}/v${alpine_release%.*}"; \
      printf '%s\n' "$apk_mirror/main" "$apk_mirror/community" > /etc/apk/repositories; \
    fi

RUN apk add --update --no-cache bash build-base apk-tools \
    && apk upgrade --no-cache --available \
    && apk add --no-cache binutils

RUN python -m pip install --no-cache-dir --upgrade "pip>=26.0" "setuptools==80.10.1" "jaraco.context>=6.1.0" \
    && pip install --no-cache-dir -r requirements.txt

COPY src /tmp/operator-tests/src
COPY test_upgrade_path.py /tmp/operator-tests/test_upgrade_path.py
COPY test_pvc_resize.py /tmp/operator-tests/test_pvc_resize.py
COPY charts/helm/rabbitmq/values.yaml /tmp/operator-tests/charts/helm/rabbitmq/values.yaml
RUN python -m unittest discover -s /tmp/operator-tests -p "test_*.py" \
    && rm -rf /tmp/operator-tests

RUN chmod 777 /usr/local/bin/user_setup && \
chmod 777 /usr/local/bin/entrypoint && \
chmod 777 /opt/operator/rabbitconstants.py && \
chmod 777 /opt/operator/rabbit_helper.py && \
chmod 777 /opt/operator/handler.py && \
chmod 777 /opt/operator/upgrade_path.py && \
chmod 777 /opt/operator/upgrade_gate.py && \
chmod 777 /opt/operator/pvc_resize.py && \
chmod 777 /opt/operator/rabbitmq.properties && \
chmod 777 /opt/operator/velero_delete_pods_rmqlocal.py
RUN /usr/local/bin/user_setup

ENTRYPOINT ["/usr/local/bin/entrypoint"]

CMD ["sh", "-c", "kopf run -n ${WATCH_NAMESPACE} --liveness=http://0.0.0.0:8081/healthz --standalone /opt/operator/handler.py"]

USER ${USER_UID}
