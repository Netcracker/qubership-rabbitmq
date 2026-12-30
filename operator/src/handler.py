# Copyright 2024-2025 NetCracker Technology Corporation
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import base64
import json
import logging
import math
import os
import pprint
import re
import threading
import time
from contextlib import contextmanager
from time import sleep
from unittest import result

import kopf
import requests
from kubernetes import client as client, config as k8s_config
from kubernetes.client import V1ObjectMeta, V1EnvVar, V1Container, V1PodSpec, \
    V1PodTemplateSpec, V1TCPSocketAction, V1ContainerPort, \
    V1ExecAction, V1EnvVarSource, V1ObjectFieldSelector, V1VolumeMount, \
    V1ResourceRequirements, V1SecretKeySelector, \
    V1Volume, V1ConfigMapVolumeSource, V1KeyToPath, V1ConfigMap, V1Lifecycle, \
    V1Handler, V1Service, V1ServiceSpec, \
    V1ServicePort, V1PersistentVolumeClaim, V1PersistentVolumeClaimSpec, \
    V1PersistentVolumeClaimVolumeSource, V1Secret, V1LabelSelector, \
    V1StatefulSetUpdateStrategy, V1DeploymentStrategy, V1DeploymentSpec, \
    V1ComponentCondition, V1ComponentStatus, V1JobSpec, V1Job, \
    V1SecretVolumeSource, V1PodSecurityContext, \
    V1SecurityContext, V1Capabilities, V1SeccompProfile, V1ContainerStateRunning, V1Probe, \
    V1EmptyDirVolumeSource, V1ProjectedVolumeSource, V1VolumeProjection, V1SecretProjection
from kubernetes.client.rest import ApiException
from kubernetes.stream import stream



import pvc_resize
import rabbitconstants
from rabbit_helper import RabbitHelper
from rabbit_helper import join_maps
from upgrade_path import (
    UpgradePlan,
    load_properties,
    plan_upgrade,
    images_by_version,
    target_from_properties,
    validate_line_versions,
    resolve_pod_version,
    nodes_reached,
    default_properties_path,
    parse_major_minor,
    VERSION_UNREADABLE,
)
from backup_helper import BackupHelper
from exceptions import DisasterRecoveryException

# fill these variables for dev purpose only
namespace = ""
backup_daemon_url = ""
dev_region = ""

BACKUP_CA_CERT_PATH = '/backupTLS/ca.crt'
CA_CERT_PATH = '/tls/ca.crt'
TLS_CERT_PATH = '/tls/tls.crt'
TLS_KEY_PATH = '/tls/tls.key'

LOGLEVEL = os.environ.get('LOGLEVEL', 'INFO').upper()
KOPFTIMEOUT = int(os.getenv("OPERATOR_WATCH_TIMEOUT", 300))

logging.basicConfig(
    filename='/proc/1/fd/1',
    filemode='w',
    level=LOGLEVEL,
    format='[%(asctiivsh0819me)s][%(levelname)-5s][category=%(name)s] %(message)s',
    datefmt='%Y-%m-%dT%H:%M:%S'
)

logger = logging.getLogger(__name__)
logger.setLevel(LOGLEVEL)
logger.info("loglevel is set to " + str(LOGLEVEL))

CLUSTER_DOWN_SINCE = 0

class FakeKubeResponse:
    def __init__(self, obj):
        import json
        self.data = json.dumps(obj)


configmap_name = 'rabbitmq-config'
config_volume = 'config-volume'
ssl_volume = 'ssl-certs'
secret_name = 'rabbitmq-default-secret'
vct_name = 'default-vct-name'
telegraf_name = 'telegraf'
username_change_attr = ('data', 'user')
password_change_attr = ('data', 'password')
credential_change_attrs = (username_change_attr, password_change_attr)
tests_name = 'rabbitmq-integration-tests'
nodeport_service_name = 'rabbitmq-nodeport'
cr_version = "v2"
api_group = os.getenv("API_GROUP", "netcracker.com")
IN_PROGRESS = "In progress"
SUCCESSFUL = "Successful"
FAILED = "Failed"

TIME_TO_WAIT_SECRET_HANDLER = 20
TIME_TO_WAIT_CONFIGMAP_HANDLER = 45

# Enabling all feature flags triggers the Mnesia -> Khepri metadata migration on
# RabbitMQ 4.0+. On clusters with a lot of metadata this can take much longer than
# the default 30s exec timeout, so it gets its own generous, configurable timeout.
FEATURE_FLAG_EXEC_TIMEOUT = int(os.getenv("FEATURE_FLAG_EXEC_TIMEOUT", "600"))
# Kill-switch for the migration validation / pre-upgrade guard checks.
ENABLE_MIGRATION_CHECKS = os.getenv("ENABLE_MIGRATION_CHECKS", "true")
# Target-version thresholds (major, minor) that gate the new checks.
KHEPRI_MIN_VERSION = (4, 0)
MIRRORING_CHECK_MIN_VERSION = (4, 2)

forbidden_statefulset_fields_update_error = "Forbidden: updates to statefulset spec for fields"
rabbit_operation_lock = threading.Lock()


@contextmanager
def rabbit_operation():
    rabbit_operation_lock.acquire()
    try:
        yield
    finally:
        rabbit_operation_lock.release()


@contextmanager
def wait_rabbit_operation(action):
    if rabbit_operation_lock.locked():
        logger.info("waiting until the current RabbitMQ operation finishes before %s" % action)
    with rabbit_operation():
        yield

immutable_statefulset_update_markers = (
    "Forbidden: updates to statefulset spec for fields",  # Kubernetes < 1.37
    "field is immutable",  # Kubernetes >= 1.37
)

positive_values = ('true', 'True', 'yes', 'Yes', '1', 'on', 'On', 'ON', True)
operator_need_to_delete_resources = os.getenv("OPERATOR_DELETE_RESOURCES", "False")
logger.info(f'OPERATOR_DELETE_RESOURCES is set to {operator_need_to_delete_resources}')
optional_delete = True
if operator_need_to_delete_resources in positive_values:
    optional_delete = False
handle_forbidden_update = os.getenv("HANDLE_FORBIDDEN_UPDATE", "True") in positive_values

k8s_client = None

try:
    k8s_config.load_incluster_config()
    k8s_client = client.ApiClient()
except k8s_config.ConfigException as e:
    k8s_client = k8s_config.new_client_from_config()

if k8s_client is None:
    import sys
    logger.exception("Can't load any kubernetes config.")
    sys.exit(1)


class KubernetesHelper:
    SA_NAMESPACE_PATH = '/var/run/secrets/kubernetes.io/serviceaccount/namespace'

    def __init__(self, spec):
        self._api_client = k8s_client
        self._workspace = KubernetesHelper.get_namespace()
        self._apps_v1_api = client.AppsV1Api(self._api_client)
        self._v1_apps_api = client.CoreV1Api(self._api_client)
        self._v1_batch_api = client.BatchV1Api(self._api_client)
        self._custom_objects_api = client.CustomObjectsApi(self._api_client)
        self._spec = spec
        self._res = spec['rabbitmq']['resources']
        self._pvs = self._spec['rabbitmq'].get('volumes')
        self._nodes = self._spec['rabbitmq'].get('nodes')
        self._selectors = self._spec['rabbitmq'].get('selectors')
        self._image_override = None
        logger.info("configuration is: " + str(spec))

    @staticmethod
    def get_namespace():
        if not namespace:
            with open(KubernetesHelper.SA_NAMESPACE_PATH) as namespace_file:
                return namespace_file.read()
        return namespace

    def delete_ignore_not_found(self, function, name, grace_period_seconds=20):
        try:
            return function(name=name, namespace=self._workspace, grace_period_seconds=grace_period_seconds)
        except ApiException as exceptondelete:
            # ignore missing objects
            if exceptondelete.status == 404:
                logger.warning("Can't delete object because it can't be found: " + str(exceptondelete))
            else:
                raise

    def get_stateful_set(self, name='rmqlocal-0'):
        return self._apps_v1_api.read_namespaced_stateful_set(name=name, namespace=self._workspace).to_dict()

    def get_security_context(self, name):
        securitycontext = self._spec[name].get('securityContext')
        if securitycontext:
            deserializedsecuritycontext = self._api_client.deserialize(FakeKubeResponse(securitycontext), 'V1PodSecurityContext')
            logger.debug("got following security context:" + str(deserializedsecuritycontext))
            return deserializedsecuritycontext
        else:
            return None

    @staticmethod
    def _is_deployment_ready(deploy) -> bool:
        desired = deploy.spec.replicas or 1
        st = deploy.status or None
        ready = (st.ready_replicas or 0) if st else 0
        updated = (st.updated_replicas or 0) if st else 0
        available = min(ready, updated)
        return desired == available

    def _wait_backup_daemon_deployment_ready(self, deployment) -> bool:
        timeout = self._spec.get('global', {}).get('podReadinessTimeout', 180)
        interval = 10
        attempts = math.ceil(timeout / interval)
        for _ in range(attempts):
            try:
                if self._is_deployment_ready(deployment):
                    return True
                logger.info("Backup daemon deployment is not ready yet.")
            except Exception as e:
                logger.debug("Cannot read backup daemon deployment yet (%s). Wait 30 seconds.", e)
            time.sleep(10)
        return False

    def get_liveness_probe(self, name):
        if self.is_hostpath():
            command = rabbitconstants.rabbitmq_hostpath_liveness_probe_command
            oldprobe = rabbitconstants.hostpath_liveness_probe
        else:
            command = rabbitconstants.rabbitmq_storageclass_liveness_probe_command
            oldprobe = rabbitconstants.storageclass_liveness_probe
        livenessprobeparameters = self._spec[name].get('livenessProbe')
        if livenessprobeparameters:
            livenessprobe = V1Probe(failure_threshold=livenessprobeparameters.get('failureThreshold', 30),
                                    initial_delay_seconds=livenessprobeparameters.get('initialDelaySeconds', 10),
                                    period_seconds=livenessprobeparameters.get('periodSeconds', 30),
                                    success_threshold=livenessprobeparameters.get('successThreshold', 1),
                                    timeout_seconds=livenessprobeparameters.get('timeoutSeconds', 15),
                                    _exec=V1ExecAction(command=command))
            return livenessprobe
        else:
            return oldprobe

    def get_readiness_probe(self, name):
        if self.is_hostpath():
            command = rabbitconstants.rabbitmq_hostpath_readiness_probe_command
            oldprobe = rabbitconstants.hostpath_readiness_probe
        else:
            command = rabbitconstants.rabbitmq_storageclass_readiness_probe_command
            oldprobe = rabbitconstants.storageclass_readiness_probe
        readinessprobeparameters = self._spec[name].get('readinessProbe')
        if readinessprobeparameters:
            readinessprobe = V1Probe(failure_threshold=readinessprobeparameters.get('failureThreshold', 90),
                                     initial_delay_seconds=readinessprobeparameters.get('initialDelaySeconds', 10),
                                     period_seconds=readinessprobeparameters.get('periodSeconds', 10),
                                     success_threshold=readinessprobeparameters.get('successThreshold', 1),
                                     timeout_seconds=readinessprobeparameters.get('timeoutSeconds', 15),
                                     _exec=V1ExecAction(command=command))
            return readinessprobe
        else:
            return oldprobe

    @staticmethod
    def get_container_security_context():
        return V1SecurityContext(
            allow_privilege_escalation=False,
            read_only_root_filesystem=True,
            capabilities=V1Capabilities(drop=["ALL"])
        )

    def get_affinity_rules(self):
        affinity = self._spec['rabbitmq'].get('affinity')
        if affinity:
            deserializedaffinity = self._api_client.deserialize(FakeKubeResponse(affinity), 'V1Affinity')
            logger.debug("got following affinity:" + str(affinity))
            return deserializedaffinity
        else:
            return None

    def wait_test_result(self):
        if 'tests' in self._spec:
            if 'waitTestResultOnJob' in self._spec['tests']:
                return self._spec['tests']['waitTestResultOnJob'] in positive_values
        return False

    def get_test_timeout(self) -> int:
        if 'tests' in self._spec:
            if 'timeout' in self._spec['tests']:
                return self._spec['tests']['timeout']
        return 1800

    def is_test_deployment_succeeded(self):
        deployment = self._apps_v1_api.read_namespaced_deployment(
            name=tests_name, namespace=self._workspace)

        for i in deployment.status.conditions:
            if i.reason == 'IntegrationTestsExecutionStatus':
                if i.type == 'Ready':
                    return True
                return False

    def is_test_deployment_failed(self):
        deployment = self._apps_v1_api.read_namespaced_deployment(
            name=tests_name, namespace=self._workspace)

        for i in deployment.status.conditions:
            if i.reason == 'IntegrationTestsExecutionStatus':
                if i.type == 'Failed':
                    return True
            return False

    def is_test_deployment_present(self):
        deployment = self._apps_v1_api.read_namespaced_deployment(
            name=tests_name, namespace=self._workspace)
        if deployment:
            return True

    def wait_test_deployment_result(self):
        timeout = self.get_test_timeout()
        time = 0
        while time < timeout and not self.is_test_deployment_present():
            sleep(10)
            time = time + 10
        logger.info("Test deployment is created, waiting for result")
        while time < timeout and not self.is_test_deployment_succeeded() and not self.is_test_deployment_failed():
            sleep(10)
            time = time + 10
        if self.is_test_deployment_succeeded():
            return True
        else:
            return False

    def get_tolerations(self):
        tolerations = self._spec['rabbitmq'].get('tolerations')
        deserializedtolerations = []
        if tolerations:
            for toleration in tolerations:
                deserializedtolerations.append(self._api_client.deserialize(FakeKubeResponse(toleration), 'V1Toleration'))
            logger.debug("got following tolerations:" + str(deserializedtolerations))
            return deserializedtolerations
        else:
            return None

    def _core_v1_api_for_exec(self):
        # stream() temporarily replaces ApiClient.request with a websocket
        # transport. A dedicated client keeps that monkey-patch off the shared
        # REST client used by concurrent kopf handlers/timers.
        return client.CoreV1Api(client.ApiClient(configuration=self._api_client.configuration))

    def exec_command_in_pod(self, pod_name, exec_command, request_timeout=30, read_timeout=30, return_code=False):
        v1api = self._core_v1_api_for_exec()
        resp = stream(v1api.connect_get_namespaced_pod_exec, pod_name, self._workspace,
                      command=exec_command,
                      stderr=True, stdin=False,
                      stdout=True, tty=False, _preload_content=False, _request_timeout=request_timeout)
        result = ''
        while resp.is_open():
            resp.update(timeout=read_timeout)
            if resp.peek_stdout():
                recv_text = resp.read_stdout()
                logger.info("STDOUT: %s" % recv_text)
                result = result + recv_text
            if resp.peek_stderr():
                logger.info("STDERR: %s" % resp.read_stderr())
            
            try:
                finished = resp.returncode is not None
            except Exception:
                finished = not resp.is_open()
            if finished:
                break

        try:
            code = resp.returncode
        except Exception as exc:
            logger.warning("could not read exec exit code: %s", exc)
            code = 0 if result else None
        resp.close()
        if return_code:
            return result, code
        return result
    
    def exec_command_in_pod_interactive(self, pod_name, commands):
        exec_command = ['/bin/sh']
        v1api = self._core_v1_api_for_exec()
        resp = stream(v1api.connect_get_namespaced_pod_exec, pod_name, self._workspace,
                      command=exec_command,
                      stderr=True, stdin=True,
                      stdout=True, tty=True, _preload_content=False, _request_timeout=30)
        result = ''
        try:
            while resp.is_open():
                resp.update(timeout=1)
                if resp.peek_stdout():
                    recv_text = resp.read_stdout()
                    logger.info("STDOUT: %s" % recv_text)
                    result += recv_text
                if resp.peek_stderr():
                    stderr_text = resp.read_stderr()
                    logger.info("STDERR: %s" % stderr_text)
                if commands:
                    command = commands.pop(0)
                    logger.info(f"Running command... {command}")
                    resp.write_stdin(command + "\n")
                    sleep(5)
                else:
                    break
        finally:
            resp.close()
        logger.info("Executed commands in pod successfully.")
        return result

    def change_password(self):
        podname = 'rmqlocal-0-0' if self.is_hostpath() else 'rmqlocal-0'
        output = self.exec_command_in_pod(pod_name=podname, exec_command=['rabbitmqctl', 'change_password',
                                                                          self.get_user_from_secret(),
                                                                          self.get_password_from_secret()])
        if output.find("does not exist") != -1:
            logger.debug("Can't change password, because there is no user "
                         "with provided creds")

    def list_rmq_pvcs(self, label_selector='app=rmqlocal'):
        return self._v1_apps_api.list_namespaced_persistent_volume_claim(namespace=self._workspace,
                                                                         label_selector=label_selector).items

    def get_pvc_annotations(self) -> dict:
        pvc_spec = self._spec.get('pvc') or {}
        metadata = pvc_spec.get('metadata') or {}
        annotations = metadata.get('annotations')
        if not annotations:
            return {}
        return dict(annotations)

    def get_expected_rmq_pvc_names(self) -> list:
        replicas = self._spec['rabbitmq']['replicas']
        if self.is_hostpath():
            if self._selectors is not None:
                return [f'rabbitmq-{idx}-rmq-pvc' for idx in range(replicas)]
            return [f'{pv_name}-rmq-pvc' for pv_name in (self._pvs or [])]
        return [f'{vct_name}-rmqlocal-{idx}' for idx in range(replicas)]

    @staticmethod
    def get_previously_managed_pvc_annotations(cr_object: dict) -> dict:
        if not cr_object:
            return {}
        pvc_status = (cr_object.get('status') or {}).get('pvcStatus') or {}
        annotations = pvc_status.get('annotations')
        if not annotations:
            return {}
        return dict(annotations)

    @staticmethod
    def _compute_managed_pvc_annotations(current: dict, desired: dict, previously_managed: dict) -> dict:
        updated = dict(current or {})
        for key, value in desired.items():
            updated[key] = value
        for key in previously_managed:
            if key not in desired:
                updated.pop(key, None)
        return updated

    def _ensure_pvc_annotations(self, pvc_name: str, desired: dict, previously_managed: dict) -> None:
        try:
            pvc = self._v1_apps_api.read_namespaced_persistent_volume_claim(pvc_name, self._workspace)
        except ApiException as exception:
            if exception.status == 404:
                logger.debug(f'PVC {pvc_name} not found, skipping annotation sync')
                return
            raise

        current = pvc.metadata.annotations or {}
        updated = self._compute_managed_pvc_annotations(current, desired, previously_managed)
        if updated == current:
            return

        pvc.metadata.annotations = updated
        try:
            self._v1_apps_api.replace_namespaced_persistent_volume_claim(pvc_name, self._workspace, pvc)
            logger.info(f'Updated annotations on PVC {pvc_name}')
        except ApiException as exception:
            logger.error(f'Failed to update annotations on PVC {pvc_name}: {exception}')

    def reconcile_pvc_annotations(self, previously_managed: dict = None) -> None:
        previously_managed = dict(previously_managed or {})
        desired = self.get_pvc_annotations()
        for pvc_name in self.get_expected_rmq_pvc_names():
            self._ensure_pvc_annotations(pvc_name, desired, previously_managed)
        if desired != previously_managed:
            self.update_pvc_status(desired)

    def update_pvc_status(self, annotations: dict) -> None:
        cr_status = self.get_custom_resource_status()
        status = cr_status.get('status') or {}
        status['pvcStatus'] = {'annotations': dict(annotations or {})}
        cr_status['status'] = status
        self.update_custom_resource_status(cr_status)

    def _fail_storage_resize(self, message):
        logger.error(message)
        self.update_status(FAILED, "Error", message)
        time.sleep(5)
        raise kopf.PermanentError(message)

    def get_rmq_pvc_sizes(self):
        """Requested storage of existing RabbitMQ data PVCs (app=rmqlocal only) and the desired storage."""
        expected = set(self.get_expected_rmq_pvc_names())
        current = {}
        for pvc in self.list_rmq_pvcs():
            requests_ = (pvc.spec.resources.requests or {}) if pvc.spec.resources else {}
            if pvc.metadata.name in expected and 'storage' in requests_:
                current[pvc.metadata.name] = requests_['storage']
        return current, self._res['storage']

    def check_storage_resize(self) -> str:
        """Validation gate. Performs no write; fails the deploy on a forbidden storage change."""
        current, desired = self.get_rmq_pvc_sizes()
        if not current:
            return pvc_resize.UNCHANGED
        largest = max(current.values(), key=pvc_resize.parse_quantity)
        smallest = min(current.values(), key=pvc_resize.parse_quantity)
        if pvc_resize.classify_size(largest, desired) == pvc_resize.SHRINK:
            classification = pvc_resize.SHRINK
        else:
            classification = pvc_resize.classify_size(smallest, desired)
        if classification == pvc_resize.UNCHANGED:
            return classification
        if self.is_hostpath():
            self._fail_storage_resize(pvc_resize.HOSTPATH_UNSUPPORTED_MESSAGE)
        if classification == pvc_resize.SHRINK:
            self._fail_storage_resize(pvc_resize.shrink_message(largest, desired))
        logger.info(f'RabbitMQ storage will be expanded from {smallest} to {desired}')
        return classification

    def patch_rmq_pvcs_storage(self, desired):
        for pvc_name in self.get_expected_rmq_pvc_names():
            try:
                pvc = self._v1_apps_api.read_namespaced_persistent_volume_claim(pvc_name, self._workspace)
            except ApiException as exception:
                if exception.status == 404:
                    continue
                raise
            if pvc_resize.size_reached(pvc.spec.resources.requests.get('storage'), desired):
                continue
            pvc.spec.resources.requests['storage'] = desired
            try:
                self._v1_apps_api.replace_namespaced_persistent_volume_claim(pvc_name, self._workspace, pvc)
            except ApiException as exception:
                try:
                    reason = json.loads(exception.body).get('message', exception.body)
                except (TypeError, ValueError):
                    reason = exception.body or exception.reason
                self._fail_storage_resize(f'PVC {pvc_name} resize is rejected: {reason}')
            logger.info(f'PVC {pvc_name} storage request is set to {desired}')

    def _read_pod_or_none(self, pod_name):
        try:
            return self._v1_apps_api.read_namespaced_pod(pod_name, self._workspace)
        except ApiException as exception:
            if exception.status == 404:
                return None
            raise

    def _set_pod_resize_finalizer(self, pod_name, present):
        for _ in range(5):
            pod = self._read_pod_or_none(pod_name)
            if pod is None:
                return
            finalizers = list(pod.metadata.finalizers or [])
            if (pvc_resize.RESIZE_FINALIZER in finalizers) == present:
                return
            if present:
                finalizers.append(pvc_resize.RESIZE_FINALIZER)
            else:
                finalizers.remove(pvc_resize.RESIZE_FINALIZER)
            body = {'metadata': {'finalizers': finalizers, 'resourceVersion': pod.metadata.resource_version}}
            try:
                self._v1_apps_api.patch_namespaced_pod(pod_name, self._workspace, body)
                return
            except ApiException as exception:
                if exception.status != 409:
                    raise
                time.sleep(2)
        self._fail_storage_resize(f'failed to update finalizer {pvc_resize.RESIZE_FINALIZER} on pod {pod_name}')

    def add_pod_resize_finalizer(self, pod_name):
        self._set_pod_resize_finalizer(pod_name, True)

    def remove_pod_resize_finalizer(self, pod_name):
        self._set_pod_resize_finalizer(pod_name, False)

    def _wait_until(self, check, timeout, message):
        """Waits until check() is true; returns the unused part of timeout, fails the deploy on expiry."""
        start = time.time()
        while not check():
            if time.time() - start >= timeout:
                self._fail_storage_resize(message)
            time.sleep(10)
        return timeout - (time.time() - start)

    def _pod_containers_stopped(self, pod_name):
        pod = self._read_pod_or_none(pod_name)
        if pod is None:
            return True
        statuses = pod.status.container_statuses or []
        return all(status.state.terminated or status.state.waiting for status in statuses)

    def _pod_ready(self, pod_name):
        pod = self._read_pod_or_none(pod_name)
        if pod is None or pod.metadata.deletion_timestamp:
            return False
        statuses = pod.status.container_statuses or []
        return bool(statuses) and all(status.ready for status in statuses)

    def _read_pvc_or_none(self, pvc_name):
        try:
            return self._v1_apps_api.read_namespaced_persistent_volume_claim(pvc_name, self._workspace)
        except ApiException as exception:
            if exception.status == 404:
                return None
            raise

    def _pvc_capacity_reached(self, pvc_name, desired):
        pvc = self._read_pvc_or_none(pvc_name)
        if pvc is None:
            return True
        return pvc_resize.size_reached((pvc.status.capacity or {}).get('storage'), desired)

    def _pvc_controller_expansion_done(self, pvc_name, desired):
        pvc = self._read_pvc_or_none(pvc_name)
        if pvc is None:
            return True
        if pvc_resize.size_reached((pvc.status.capacity or {}).get('storage'), desired):
            return True
        return any(condition.type == 'FileSystemResizePending' and condition.status == 'True'
                   for condition in pvc.status.conditions or [])

    def hold_rabbit_pod_down(self, pod_name):
        pod = self._read_pod_or_none(pod_name)
        if pod is not None and not pod.metadata.deletion_timestamp:
            self.add_pod_resize_finalizer(pod_name)
            self.delete_ignore_not_found(self._v1_apps_api.delete_namespaced_pod, name=pod_name,
                                         grace_period_seconds=None)
        self._wait_until(lambda: self._pod_containers_stopped(pod_name), pvc_resize.RESIZE_TIMEOUT_SECONDS,
                         f'pod {pod_name} did not stop for PVC resize')

    def resize_rabbit_broker(self, ordinal, desired, nodes, recovering=False):
        pod_name, pvc_name = f'rmqlocal-{ordinal}', f'{vct_name}-rmqlocal-{ordinal}'
        logger.info(f'resizing PVC {pvc_name} of broker {pod_name}')
        if not recovering:
            self.check_cluster_state(replicas=nodes)
            if not self._pod_ready(pod_name):
                self._fail_storage_resize(pvc_resize.not_ready_message(pod_name))
        self.hold_rabbit_pod_down(pod_name)
        budget = self._wait_until(lambda: self._pvc_controller_expansion_done(pvc_name, desired),
                                  pvc_resize.RESIZE_TIMEOUT_SECONDS, pvc_resize.timeout_message(ordinal))
        self.remove_pod_resize_finalizer(pod_name)
        self._wait_until(lambda: self._pod_ready(pod_name), pvc_resize.RESIZE_TIMEOUT_SECONDS,
                         f'pod {pod_name} did not become Ready after PVC resize')
        self._wait_until(lambda: self._pvc_capacity_reached(pvc_name, desired), max(budget, 0),
                         pvc_resize.timeout_message(ordinal))
        self.check_cluster_state(replicas=nodes)
        logger.info(f'broker {pod_name} runs on resized PVC {pvc_name}')

    def resize_rabbit_brokers(self, classification, desired):
        nodes = self.get_rabbit_pods_count()
        held = {pod.metadata.name for pod in self.get_rabbit_pods().items
                if pvc_resize.RESIZE_FINALIZER in (pod.metadata.finalizers or [])}
        for ordinal in pvc_resize.descending_ordinals(min(self._spec['rabbitmq']['replicas'], nodes)):
            pod_name, pvc_name = f'rmqlocal-{ordinal}', f'{vct_name}-rmqlocal-{ordinal}'
            if classification == pvc_resize.GROW or pod_name in held \
                    or not self._pvc_capacity_reached(pvc_name, desired):
                self.resize_rabbit_broker(ordinal, desired, nodes, recovering=pod_name in held)

    def apply_storage_resize(self, classification, cycle_brokers=True):
        """Grows the RabbitMQ PVCs and cycles brokers; resumes a run interrupted on a previous deploy."""
        if self.is_hostpath():
            return
        desired = self._res['storage']
        if classification == pvc_resize.GROW:
            self.patch_rmq_pvcs_storage(desired)
        if cycle_brokers:
            self.resize_rabbit_brokers(classification, desired)

    def list_stateful_sets(self, label_selector='app=rmqlocal'):
        return self._apps_v1_api.list_namespaced_stateful_set(namespace=self._workspace, label_selector=label_selector)

    def is_rabbitmq_pod(self, podname):
        pattern1 = re.compile(r'^rmqlocal-[0-9]+$')
        pattern2 = re.compile(r'^rmqlocal-[0-9]+-0$')
        if pattern1.match(podname):
            return True
        elif pattern2.match(podname):
            return True
        return False

    def is_rabbitmq_hostpath_service(self, servicename):
        pattern2 = re.compile(r'^rmqlocal-[0-9]+-0$')
        if pattern2.match(servicename):
            return True
        return False

    def is_rabbitmq_hostpath_statefulset(self, statefulsetname):
        pattern1 = re.compile(r'^rmqlocal-[0-9]+$')
        if pattern1.match(statefulsetname):
            return True
        return False

    def delete_hostpath_configs_after_downscaling(self):
        # PVCs aren't deleted to keep the same behaviour as was before operator
        allowed_services = []
        allowed_pods = []
        allowed_statefulsets = []
        for idx in range(0, self._spec['rabbitmq']['replicas']):
            allowed_pods.append(f'rmqlocal-{idx}-0')
            allowed_services.append(f'rmqlocal-{idx}-0')
            allowed_statefulsets.append(f'rmqlocal-{idx}')

        for service in self._v1_apps_api.list_namespaced_service(self._workspace).items:
            if service.metadata.name not in allowed_services and self.is_rabbitmq_hostpath_service(service.metadata.name):
                self.delete_ignore_not_found(self._v1_apps_api.delete_namespaced_service, name=service.metadata.name)

        for statefulset in self._apps_v1_api.list_namespaced_stateful_set(self._workspace).items:
            if statefulset.metadata.name not in allowed_statefulsets and self.is_rabbitmq_hostpath_statefulset(statefulset.metadata.name):
                self.delete_ignore_not_found(self._apps_v1_api.delete_namespaced_stateful_set,
                                             name=statefulset.metadata.name)

        for pod in self._v1_apps_api.list_namespaced_pod(self._workspace).items:
            if pod.metadata.name not in allowed_pods and self.is_rabbitmq_pod(pod.metadata.name):
                self.delete_ignore_not_found(self._v1_apps_api.delete_namespaced_pod, name=pod.metadata.name)

    def is_rmq_statefulset_present(self, statefulset_name):
        statefulsets = self._apps_v1_api.list_namespaced_stateful_set(namespace=self._workspace)
        exists = list(filter(lambda x: x.metadata.name == statefulset_name, statefulsets.items))
        return len(exists) != 0

    def is_any_rmq_statefulset_present(self):
        if self.is_rmq_statefulset_present("rmqlocal"):
            return True
        else:
            replicas = self._spec['rabbitmq']['replicas']
            for idx in range(0, replicas):
                if self.is_rmq_statefulset_present(f'rmqlocal-{idx}'):
                    return True
        return False

    def is_run_tests(self):
        if 'tests' in self._spec:
            if 'runTests' in self._spec['tests']:
                return self._spec['tests']['runTests'] in positive_values
        return False

    def is_run_tests_only(self):
        if 'tests' in self._spec:
            if 'runTestsOnly' in self._spec['tests']:
                return self._spec['tests']['runTestsOnly'] in positive_values
        return False

    def is_service_present(self, service_name):
        services = self._v1_apps_api.list_namespaced_service(self._workspace)
        exists = list(filter(lambda x: x.metadata.name == service_name, services.items))
        return len(exists) != 0

    def is_pvc_for_pv_present(self, pv_name):
        pvcs = self._v1_apps_api.list_namespaced_persistent_volume_claim(self._workspace)
        exists = list(filter(lambda x: x.metadata.name == f'{pv_name}-rmq-pvc', pvcs.items))
        return len(exists) != 0

    def update_stateful_set(self, name, pv_name=None, node_name=None):
        if self.is_rmq_statefulset_present(name):
            self._update_already_presented_rmq_statefulset(name, pv_name, node_name)
        else:
            logger.info(f'apply stateful set with name: {name}')
            statefulsetbody = self.generate_stateful_set_body(name, pv_name=pv_name, node_name=node_name)
            self._apps_v1_api.create_namespaced_stateful_set(self._workspace, statefulsetbody)

    def _update_already_presented_rmq_statefulset(self, name, pv_name=None, node_name=None):
        logger.info(f'update stateful set with name: {name}')
        statefulset_body = self.generate_stateful_set_body(name, pv_name=pv_name, node_name=node_name)
        need_to_process_forbidden_field_update = False
        try:
            logger.info('Replace already presented statefulset')
            self._apps_v1_api.replace_namespaced_stateful_set(name, self._workspace, statefulset_body)
        except ApiException as exception:
            exception_body = exception.body or ""
            if handle_forbidden_update and any(marker in exception_body for marker in immutable_statefulset_update_markers):
                need_to_process_forbidden_field_update = True
            else:
                raise exception
        if need_to_process_forbidden_field_update:
            logger.info('Generated statefulset body has forbidden updated fields. Delete presented statefulset')
            self._apps_v1_api.delete_namespaced_stateful_set(name, self._workspace, propagation_policy="Orphan")
            sleep(5)
            logger.info('Upload generated statefulset')
            self._apps_v1_api.create_namespaced_stateful_set(self._workspace, statefulset_body)

    def apply_pvc(self, pv_name=None, number=None):
        # todo app and rabbitmq-app - params
        logger.info(f'creating pvc, storage class: {self.get_pv_storageclass()}')
        selector = None
        if self._selectors is not None:
            selector_key, selector_value = self._selectors[number].split('=')
            selector = V1LabelSelector(match_labels={selector_key: selector_value})
            pvc_prefix = f'rabbitmq-{number}'
        else:
            pvc_prefix = pv_name
        pvc_labels = self.get_default_labels()
        pvc_labels["app"] = "rmqlocal"
        pvc_labels["rabbitmq-app"] = "rmqlocal"
        pvc_labels["cloud-backuper.netcracker.com/exclude-from-physical-backup"] = "true"
        pvc_annotations = self.get_pvc_annotations() or None
        pvc = V1PersistentVolumeClaim(api_version='v1', kind='PersistentVolumeClaim',
                                      metadata=V1ObjectMeta(name=f'{pvc_prefix}-rmq-pvc',
                                                            labels=pvc_labels,
                                                            annotations=pvc_annotations),
                                      spec=V1PersistentVolumeClaimSpec(access_modes=['ReadWriteOnce'],
                                                                       resources=V1ResourceRequirements(
                                                                           requests={'storage': self._res['storage']}),
                                                                       volume_name=pv_name, selector=selector,
                                                                       storage_class_name=self.get_pv_storageclass()))
        logger.debug("pvc config:" + str(pvc))
        self._v1_apps_api.create_namespaced_persistent_volume_claim(self._workspace, pvc)

    def is_hostpath(self):
        return self._spec['rabbitmq']['hostpath_configuration']

    def is_hostpath_installed(self):
        if not self.is_rmq_configmap_present():
            # TODO throw error maybe?
            return False
        v1configmap = self._v1_apps_api.read_namespaced_config_map(name=configmap_name, namespace=self._workspace)
        return 'rabbit_peer_discovery_classic_config' in v1configmap.data['rabbitmq.conf']

    def get_cookie_from_secret(self):
        v1secret = self._v1_apps_api.read_namespaced_secret(name=secret_name, namespace=self._workspace)
        return base64.b64decode(v1secret.data['rmqcookie']).decode()

    def get_user_from_secret(self):
        v1secret = self._v1_apps_api.read_namespaced_secret(name=secret_name, namespace=self._workspace)
        return base64.b64decode(v1secret.data['user']).decode()

    def get_old_user_from_secret(self):
        v1secret = self._v1_apps_api.read_namespaced_secret(name=old_secret_name, namespace=self._workspace)
        return base64.b64decode(v1secret.data['user']).decode()

    def get_password_from_secret(self):
        v1secret = self._v1_apps_api.read_namespaced_secret(name=secret_name, namespace=self._workspace)
        return base64.b64decode(v1secret.data['password']).decode()

    def is_auto_reboot(self):
        if 'auto_reboot' in self._spec['rabbitmq']:
            return self._spec['rabbitmq']['auto_reboot']
        return False

    def is_clean_rabbitmq_pvs(self):
        if 'clean_rabbitmq_pvs' in self._spec['rabbitmq']:
            return self._spec['rabbitmq']['clean_rabbitmq_pvs']
        return False

    def is_ipv6_enabled(self):
        if 'ipv6_enabled' in self._spec['rabbitmq']:
            return self._spec['rabbitmq']['ipv6_enabled']
        return False

    def is_ssl_enabled(self):
        if 'ssl_enabled' in self._spec['rabbitmq']:
            return self._spec['rabbitmq']['ssl_enabled']
        return False

    def is_ldap_enabled(self):
        if 'ldap_enabled' in self._spec['rabbitmq']:
            return self._spec['rabbitmq']['ldap_enabled']
        return False

    def is_ldap_ssl_enabled(self):
        if 'ldap_ssl_enabled' in self._spec['rabbitmq']:
            return self._spec['rabbitmq']['ldap_ssl_enabled']
        return False

    def get_backup_daemon_auth(self):
        return BACKUP_CA_CERT_PATH if os.path.exists(BACKUP_CA_CERT_PATH) else None

    def is_nonencrypted_access(self):
        if 'nonencrypted_access' in self._spec['rabbitmq']:
            return self._spec['rabbitmq']['nonencrypted_access']
        return True

    def get_pv_storageclass(self):
        if 'storageclass' in self._res:
            logger.debug("found storage class element: " + str(self._res['storageclass']))
            return self._res['storageclass']
        return None

    def check_custom_params(self):
        if 'custom_params' in self._spec['rabbitmq']:
            return True
        return False

    def get_user_name(self):
        if self.check_custom_params() and 'rabbitmq_default_user' in self._spec['rabbitmq']['custom_params']:
            return self._spec['rabbitmq']['custom_params']['rabbitmq_default_user']
        return 'guest'

    def get_password(self):
        if self.check_custom_params() and 'rabbitmq_default_password' in self._spec['rabbitmq']['custom_params']:
            return self._spec['rabbitmq']['custom_params']['rabbitmq_default_password']
        return 'guest'

    def get_volume_mounts(self):
        # ConfigMap keys mounted via subPath so image defaults under /etc/rabbitmq/conf.d stay visible.
        mounts = [
            V1VolumeMount(name=config_volume, mount_path='/etc/rabbitmq/rabbitmq.conf',
                          sub_path='rabbitmq.conf', read_only=True),
            V1VolumeMount(name=config_volume, mount_path='/etc/rabbitmq/enabled_plugins',
                          sub_path='enabled_plugins', read_only=True),
            V1VolumeMount(name=config_volume, mount_path='/etc/rabbitmq/advanced.config',
                          sub_path='advanced.config', read_only=True),
        ]
        if self.is_hostpath():
            mounts.append(V1VolumeMount(name='rmqvolumedatamount', mount_path='/var/lib/rabbitmq'))
        else:
            mounts.append(V1VolumeMount(name=vct_name, mount_path='/var/lib/rabbitmq'))
        mounts.append(V1VolumeMount(name='tmp', mount_path='/tmp'))
        mounts.append(V1VolumeMount(name='rabbitmq-log', mount_path='/var/log/rabbitmq'))
        if self.is_ipv6_enabled():
            mounts.append(V1VolumeMount(name=config_volume, mount_path='/etc/rabbitmq/erl_inetrc',
                                        sub_path='erl_inetrc', read_only=True))
        if self.is_ssl_enabled():
            mounts.append(V1VolumeMount(name=ssl_volume, mount_path='/tls'))
        if self.is_ldap_enabled():
            mounts.append(V1VolumeMount(name='ldap-credentials', mount_path='/ldap-credentials'))
            if self.is_ldap_ssl_enabled():
                mounts.append(V1VolumeMount(name='trusted-certs', mount_path='/trusted-certs'))
        mounts.append(V1VolumeMount(name='rabbitmq-pod-secrets',
                                    mount_path='/etc/secrets/rabbitmq-pod-secrets',
                                    read_only=True))
        return mounts

    def get_volume_claim_templates(self):
        if self.is_hostpath():
            return None
        else:
            labels = self.get_default_labels()
            labels["cloud-backuper.netcracker.com/exclude-from-physical-backup"] = "true"
            vct_annotations = join_maps({
                'volume.beta.kubernetes.io/storage-class': self._res['storageclass'],
            }, self.get_pvc_annotations())
            return [V1PersistentVolumeClaim(api_version='v1',
                                            metadata=V1ObjectMeta(annotations=vct_annotations,
                                                name=vct_name,
                                                labels=labels),
                                            spec=V1PersistentVolumeClaimSpec(
                                                access_modes=['ReadWriteOnce'],
                                                storage_class_name=self._res['storageclass'],
                                                resources=V1ResourceRequirements(
                                                    requests={'storage': self._res['storage']})))]

    def get_volumes(self, pv_name):
        common_volumes = [
            V1Volume(name='tmp', empty_dir=V1EmptyDirVolumeSource(size_limit='8Mi')),
            V1Volume(name='rabbitmq-log', empty_dir=V1EmptyDirVolumeSource(size_limit='64Mi')),
        ]
        if self.is_hostpath():
            return [V1Volume(name=config_volume,
                             config_map=V1ConfigMapVolumeSource(name=configmap_name,
                                                                default_mode=420, items=[V1KeyToPath(key='rabbitmq.conf', path='rabbitmq.conf'),
                                                                                         V1KeyToPath(key='enabled_plugins', path='enabled_plugins'),
                                                                                         V1KeyToPath(key='advanced.config', path='advanced.config')])),
                    V1Volume(name='rmqvolumedatamount',
                             persistent_volume_claim=V1PersistentVolumeClaimVolumeSource(
                                 claim_name=f'{pv_name}-rmq-pvc'))] + common_volumes
        else:
            return [V1Volume(name=config_volume,
                             config_map=V1ConfigMapVolumeSource(name=configmap_name,
                                                                default_mode=420, items=[V1KeyToPath(key='rabbitmq.conf', path='rabbitmq.conf'),
                                                                                         V1KeyToPath(key='enabled_plugins', path='enabled_plugins'),
                                                                                         V1KeyToPath(key='advanced.config', path='advanced.config')]))] + common_volumes

    def generate_telegraf_deployment_config_body(self):
        telegraf_resources = V1ResourceRequirements(limits={'cpu': '100m', 'memory': '100Mi'},
                                                    requests={'cpu': '100m', 'memory': '100Mi'})

        telegraf_image = self._spec['telegraf']['dockerImage']
        image_pull_policy = 'Always' if 'latest' in telegraf_image.lower() \
            else 'IfNotPresent'

        pod_envs = [
            V1EnvVar(name='INFLUXDB_DEBUG',
                     value_from=V1EnvVarSource(
                         secret_key_ref=V1SecretKeySelector(
                             key='influxdb-debug',
                             name='rabbitmq-monitoring'))),
            V1EnvVar(name='METRIC_COLLECTION_INTERVAL',
                     value_from=V1EnvVarSource(
                         secret_key_ref=V1SecretKeySelector(
                             key='metric-collection-interval',
                             name='rabbitmq-monitoring'))),
            V1EnvVar(name='INFLUXDB_URL',
                     value_from=V1EnvVarSource(
                         secret_key_ref=V1SecretKeySelector(
                             key='influxdb-url',
                             name='rabbitmq-monitoring'))),
            V1EnvVar(name='INFLUXDB_DATABASE',
                     value_from=V1EnvVarSource(
                         secret_key_ref=V1SecretKeySelector(
                             key='influxdb-database',
                             name='rabbitmq-monitoring'))),
            V1EnvVar(name='RABBITMQ_MONITORING_SECRETS_DIR', value='/etc/secrets/rabbitmq-monitoring-pod-secrets'),
            V1EnvVar(name='RABBITMQ_HOST', value='rabbitmq'),
            V1EnvVar(name='NAMESPACE', value_from=V1EnvVarSource(field_ref=V1ObjectFieldSelector(field_path='metadata.namespace')))]

        telegraf_labels = {'name': telegraf_name, 'component': telegraf_name}
        telegraf_custom_labels = self.get_custom_labels(telegraf_labels, 'telegraf')

        liveness = V1Probe(
            tcp_socket=V1TCPSocketAction(port=8096),
            initial_delay_seconds=30,
            timeout_seconds=5,
            period_seconds=15,
            success_threshold=1,
            failure_threshold=20,
        )

        readiness = V1Probe(
            tcp_socket=V1TCPSocketAction(port=8096),
            initial_delay_seconds=30,
            timeout_seconds=5,
            period_seconds=15,
            success_threshold=1,
            failure_threshold=20,
        )
        telegraf_default_mode = 420
        telegraf_pod_secrets_volume = V1Volume(
            name='rabbitmq-monitoring-pod-secrets',
            projected=V1ProjectedVolumeSource(
                default_mode=telegraf_default_mode,
                sources=[
                    V1VolumeProjection(
                        secret=V1SecretProjection(
                            name='rabbitmq-monitoring',
                            items=[
                                V1KeyToPath(key='influxdb-user', path='influxdb_user'),
                                V1KeyToPath(key='influxdb-password', path='influxdb_password'),
                            ]
                        )
                    ),
                    V1VolumeProjection(
                        secret=V1SecretProjection(
                            name=secret_name,
                            items=[
                                V1KeyToPath(key='user', path='RABBITMQ_USER'),
                                V1KeyToPath(key='password', path='RABBITMQ_PASSWORD'),
                            ]
                        )
                    ),
                ]
            )
        )
        telegraf_pod_secrets_mount = V1VolumeMount(
            name='rabbitmq-monitoring-pod-secrets',
            mount_path='/etc/secrets/rabbitmq-monitoring-pod-secrets',
            read_only=True
        )
        podtemplate = V1PodTemplateSpec(
            metadata=V1ObjectMeta(labels=telegraf_custom_labels),
            spec=V1PodSpec(containers=[V1Container(name=telegraf_name,
                                                   image=telegraf_image,
                                                   env=pod_envs,
                                                   termination_message_path='/dev/termination-log',
                                                   image_pull_policy=image_pull_policy,
                                                   resources=telegraf_resources,
                                                   volume_mounts=[
                                                       telegraf_pod_secrets_mount,
                                                       V1VolumeMount(name='tmp', mount_path='/tmp'),
                                                   ],
                                                   security_context=self.get_container_security_context(),
                                                   readiness_probe=readiness,
                                                   liveness_probe=liveness)],
                           volumes=[
                               telegraf_pod_secrets_volume,
                               V1Volume(name='tmp', empty_dir=V1EmptyDirVolumeSource(size_limit='16Mi')),
                           ],
                           security_context=self.get_security_context("telegraf"),
                           affinity=self.get_affinity_rules(),
                           tolerations=self.get_tolerations(),
                           restart_policy='Always',
                           service_account='rabbitmq-operator',  # ToDo maybe need custom SA
                           termination_grace_period_seconds=30))

        spec = V1DeploymentSpec(replicas=1,
                                strategy=V1DeploymentStrategy(type='Recreate'),
                                selector=V1LabelSelector(match_labels={'name': telegraf_name,
                                                                       'component': telegraf_name}),
                                template=podtemplate)

        meta = V1ObjectMeta(name=telegraf_name)

        body = client.V1Deployment(metadata=meta, spec=spec)
        logger.debug("telegraf dc body: " + str(body))
        return body

    def apply_telegraf_dc(self):
        dcbody = self.generate_telegraf_deployment_config_body()
        self._apps_v1_api.create_namespaced_deployment(self._workspace, dcbody)

    def get_rabbit_pods(self):
        return self._v1_apps_api.list_namespaced_pod(
            namespace=self._workspace,
            label_selector='app=rmqlocal'
        )

    def check_rabbit_pods_readiness(self) -> bool:
        logger.info(f'Checking rabbit pods readiness ...')
        if not self._check_required_rabbit_pods_presented():
            return False
        pods_ready = self._check_rabbit_pods_running()
        logger.info(f'Rabbit pods ready: {pods_ready}')
        return pods_ready

    def _check_required_rabbit_pods_presented(self) -> bool:
        replicas_count = self._spec['rabbitmq']['replicas']
        pods = []
        for i in range(0, 30):
            pods = (self.get_rabbit_pods()).items
            if len(pods) == replicas_count:
                break
            time.sleep(30)
        if len(pods) != replicas_count:
            logger.info(f'There is not enough rabbit pods. Specified: '
                        f'{replicas_count}, presented: {len(pods)}')
            return False
        else:
            return True

    def _check_rabbit_pods_running(self) -> bool:
        for i in range(0, 30):
            pods_ready = True
            pods = (self.get_rabbit_pods()).items
            for pod in pods:
                statuses = pod.status.container_statuses
                all_containers_running = all([status.ready for status in statuses]) if statuses else False
                pods_ready &= all_containers_running
            if pods_ready is False:
                logger.debug('Rabbit pods are not ready yet. Wait 30 seconds.')
                time.sleep(30)
            else:
                break
        return pods_ready

    def get_rabbit_pods_count(self):
        return len((self.get_rabbit_pods()).items)

    def is_deployment_present(self, name):
        deployments = self._apps_v1_api.list_namespaced_deployment(
            namespace=self._workspace)
        exists = list(
            filter(lambda x: x.metadata.name == name,
                   deployments.items))
        return len(exists) != 0

    def update_telegraf_deployment(self):
        logger.debug("updating telegraf deployment ...")
        deployment_body = self.generate_telegraf_deployment_config_body()
        if self.is_deployment_present(telegraf_name):
            self._apps_v1_api.patch_namespaced_deployment(
                name=telegraf_name,
                namespace=self._workspace,
                body=deployment_body)
        else:
            self._apps_v1_api.create_namespaced_deployment(
                namespace=self._workspace,
                body=deployment_body)
        for pod in self._v1_apps_api.list_namespaced_pod(self._workspace).items:
            if telegraf_name in pod.metadata.name:
                self.delete_ignore_not_found(self._v1_apps_api.delete_namespaced_pod, name=pod.metadata.name)

    def is_telegraf_enabled(self):
        if 'telegraf' in self._spec and self._spec['telegraf'].get('install') in positive_values:
            return True
        return False

    def generate_stateful_set_body(self, name, pv_name=None, node_name=None):
        livenessprobe = self.get_liveness_probe('rabbitmq')
        readinessprobe = self.get_readiness_probe('rabbitmq')
        rabbit_replicas = self._spec['rabbitmq']['replicas']
        longname = 'true'
        in_pod_node_name = 'rabbit@$(MY_POD_NAME).$(BROKER_NAME_INTERNAL).$(MY_POD_NAMESPACE).svc.cluster.local'
        nodeselector = None
        lifecycle = V1Lifecycle(pre_stop=V1Handler(_exec=V1ExecAction(
            command=rabbitconstants.rabbitmq_storage_class_pre_stop_command)))

        if self.is_hostpath():
            longname = 'false'
            in_pod_node_name = 'rabbit@$(BROKER_NAME_INTERNAL)-0'
            rabbit_replicas = 1
            nodeselector = {'kubernetes.io/hostname': node_name}
            lifecycle = None

        logger.debug("resources:" + str(self._res))
        sts_labels = self.get_default_labels()
        sts_labels["app"] = "rmqlocal"
        sts_labels["rabbitmq-app"] = name
        sts_labels["name"] = "rabbitmq"
        sts_labels["app.kubernetes.io/name"] = "rabbitmq"
        sts_labels["app.kubernetes.io/instance"] = f'rabbitmq-{self._workspace}'
        sts_labels["velero.io/exclude-from-backup"] = "true"
        meta = V1ObjectMeta(labels=sts_labels, name=name, namespace=self._workspace)
        rabbitmq_image = self._image_override or self._spec['rabbitmq']['dockerImage']
        image_pull_policy = 'Always' if 'main' in rabbitmq_image.lower() else 'IfNotPresent'
        if self.is_ipv6_enabled():
            volumes = self.get_volumes(pv_name)
            volumes[0].config_map.items.extend([V1KeyToPath(key='erl_inetrc', path='erl_inetrc')])
        else:
            volumes = self.get_volumes(pv_name)
        if self.is_ssl_enabled():
            ssl_secret_name = self._spec['rabbitmq']['ssl_secret_name']
            volumes.append(V1Volume(name=ssl_volume,
                                    secret=V1SecretVolumeSource(secret_name=ssl_secret_name, default_mode=420)))
        if self.is_ldap_enabled():
            volumes.append(V1Volume(name='ldap-credentials',
                                    secret=V1SecretVolumeSource(secret_name='ldap-credentials',
                                                                items=[V1KeyToPath(key='LDAP_ADMIN_USER', path='LDAP_ADMIN_USER'),
                                                                       V1KeyToPath(key='LDAP_ADMIN_PASSWORD', path='LDAP_ADMIN_PASSWORD')])))
        if self.is_ldap_enabled() and self.is_ldap_ssl_enabled():
            volumes.append(V1Volume(name='trusted-certs',
                                    secret=V1SecretVolumeSource(secret_name='rabbitmq-trusted-certs')))
        default_mode = 420
        volumes.append(V1Volume(
            name='rabbitmq-pod-secrets',
            projected=V1ProjectedVolumeSource(
                default_mode=default_mode,
                sources=[V1VolumeProjection(
                    secret=V1SecretProjection(
                        name=secret_name,
                        items=[
                            V1KeyToPath(key='user', path='RABBITMQ_DEFAULT_USER'),
                            V1KeyToPath(key='password', path='RABBITMQ_DEFAULT_PASS'),
                            V1KeyToPath(key='rmqcookie', path='RABBITMQ_COOKIE'),
                        ]
                    )
                )]
            )
        ))
        rabbit_labels = {'app': 'rmqlocal', 'deploymentconfig': name}
        rabbit_custom_labels = self.get_custom_labels(rabbit_labels, 'rabbitmq')
        rabbit_annotations = {'pre.hook.backup.velero.io/command': '["sync"]'}
        rabbit_custom_annotations = self.get_custom_annotations(rabbit_annotations, 'rabbitmq')
        pod_template_spec = V1PodTemplateSpec(
            metadata=V1ObjectMeta(labels=rabbit_custom_labels, annotations=rabbit_custom_annotations),
            spec=V1PodSpec(volumes=volumes, node_selector=nodeselector,
                           affinity=self.get_affinity_rules(),
                           tolerations=self.get_tolerations(),
                           service_account_name='rabbitmq',
                           containers=[V1Container(image=rabbitmq_image, name=name,
                                                   resources=V1ResourceRequirements(
                                                       limits={'cpu': self._res['limits']['cpu'],
                                                               'memory': self._res['limits']['memory']},
                                                       requests={'cpu': self._res['requests']['cpu'],
                                                                 'memory': self._res['requests']['memory']}),
                                                   volume_mounts=self.get_volume_mounts(),
                                                   env=[V1EnvVar(name='BROKER_NAME_INTERNAL', value=name),
                                                        V1EnvVar(name='AUTOCLUSTER_DELAY', value='2000'),
                                                        V1EnvVar(name='MY_NODE_NAME', value_from=V1EnvVarSource(field_ref=V1ObjectFieldSelector(field_path='spec.nodeName'))),
                                                        V1EnvVar(name='MY_POD_NAME', value_from=V1EnvVarSource(field_ref=V1ObjectFieldSelector(field_path='metadata.name'))),
                                                        V1EnvVar(name='MY_POD_NAMESPACE', value_from=V1EnvVarSource(field_ref=V1ObjectFieldSelector(field_path='metadata.namespace'))),
                                                        V1EnvVar(name='MY_POD_IP', value_from=V1EnvVarSource(field_ref=V1ObjectFieldSelector(field_path='status.podIP'))),
                                                        V1EnvVar(name='MY_POD_SERVICE_ACCOUNT', value_from=V1EnvVarSource(field_ref=V1ObjectFieldSelector(field_path='spec.serviceAccountName'))),
                                                        V1EnvVar(name='RABBITMQ_USE_LONGNAME', value=longname),
                                                        V1EnvVar(name='RABBITMQ_NODENAME', value=in_pod_node_name),
                                                        V1EnvVar(name='K8S_HOSTNAME_SUFFIX', value='.' + name + '.$(MY_POD_NAMESPACE).svc.cluster.local'),
                                                        V1EnvVar(name='K8S_SERVICE_NAME', value=name),
                                                        V1EnvVar(name='CLEANUP_WARN_ONLY', value='true'),
                                                        V1EnvVar(name='AUTOCLUSTER_CLEANUP', value='false'),
                                                        V1EnvVar(name='RABBITMQ_POD_SECRETS_DIR', value='/etc/secrets/rabbitmq-pod-secrets'),
                                                        V1EnvVar(name='RABBITMQ_ENABLE_IPV6', value=str(self.is_ipv6_enabled())),
                                                        *self.get_additional_environment_variables()
                                                        ],
                                                   ports=[V1ContainerPort(container_port=15672, protocol='TCP'),
                                                          V1ContainerPort(container_port=4369, protocol='TCP'),
                                                          V1ContainerPort(container_port=5671, protocol='TCP'),
                                                          V1ContainerPort(container_port=5672, protocol='TCP'),
                                                          V1ContainerPort(container_port=15671, protocol='TCP'),
                                                          V1ContainerPort(container_port=25672, protocol='TCP'),
                                                          V1ContainerPort(container_port=15692, protocol='TCP')
                                                          ],
                                                   image_pull_policy=image_pull_policy,
                                                   lifecycle=lifecycle,
                                                   readiness_probe=readinessprobe,
                                                   liveness_probe=livenessprobe,
                                                   security_context=self.get_container_security_context()
                                                   )],
                           security_context=self.get_security_context("rabbitmq"),
                           priority_class_name=self._spec['rabbitmq'].get('priorityClassName')
                           )
        )
        if self.is_ipv6_enabled():
            pod_template_spec.spec.containers[0].env.extend(
                [
                    V1EnvVar(name='RABBITMQ_SERVER_ADDITIONAL_ERL_ARGS', value="-kernel inetrc '/etc/rabbitmq/erl_inetrc' -proto_dist inet6_tcp"),
                    V1EnvVar(name='RABBITMQ_CTL_ERL_ARGS', value="-proto_dist inet6_tcp"),
                ]
            )

        if self.is_ldap_enabled():
            pod_template_spec.spec.containers[0].env.extend(
                [
                    V1EnvVar(name='LDAP_ADMIN_USER', value_from=V1EnvVarSource(secret_key_ref=V1SecretKeySelector(key='LDAP_ADMIN_USER', name='ldap-credentials'))),
                    V1EnvVar(name='LDAP_ADMIN_PASSWORD', value_from=V1EnvVarSource(secret_key_ref=V1SecretKeySelector(key='LDAP_ADMIN_PASSWORD', name='ldap-credentials')))
                ]
            )

        spec = client.V1StatefulSetSpec(
            replicas=rabbit_replicas,
            pod_management_policy="Parallel",
            template=pod_template_spec, update_strategy=V1StatefulSetUpdateStrategy(type='OnDelete'),
            service_name=name,
            selector=client.V1LabelSelector(match_labels={'app': 'rmqlocal', 'deploymentconfig': name}),
            volume_claim_templates=self.get_volume_claim_templates()

        )
        body = client.V1StatefulSet(metadata=meta, spec=spec)
        logger.debug("statefulset body: " + str(body))
        return body

    def get_additional_environment_variables(self) -> list:
        variables_map = {}
        if 'environmentVariables' in self._spec['rabbitmq']:
            for variable in self._spec['rabbitmq']['environmentVariables']:
                parts = variable.split('=')
                if len(parts) != 2:
                    logger.error(f'Environment variable "{variable}" is incorrect')
                else:
                    name = parts[0].strip()
                    value = parts[1].strip()
                    variables_map[name] = value
        return [V1EnvVar(name=name, value=value) for name, value in variables_map.items()]

    def get_custom_labels(self, own_labels: dict, spec_path: str) -> dict:
        _global = self._spec.get('global', None)
        global_labels = _global.get('customLabels', None) if _global is not None else None
        custom_labels = self._spec[spec_path].get('customLabels', None)
        return join_maps(join_maps(global_labels, custom_labels), join_maps(own_labels, self.get_default_labels()))

    def get_custom_annotations(self, own_annotations: dict, spec_path: str) -> dict:
        custom_annotations = self._spec[spec_path].get('customAnnotations', None)
        return join_maps(own_annotations, custom_annotations)

    def get_default_labels(self) -> dict:
        _global = self._spec.get('global') or {}
        default_labels = _global.get('defaultLabels') or {}
        return dict(default_labels)

    def update_hostpath_stateful_sets(self):
        replicas = self._spec['rabbitmq']['replicas']
        if self._selectors is not None:
            for idx in range(0, replicas):
                if not self.is_pvc_for_pv_present(f'rabbitmq-{idx}'):
                    if self._pvs is not None:
                        self.apply_pvc(pv_name=self._pvs[idx], number=idx)
                    else:
                        self.apply_pvc(number=idx)
                self.update_stateful_set(f'rmqlocal-{idx}', f'rabbitmq-{idx}', self._nodes[idx])
        else:
            for idx in range(0, replicas):
                if not self.is_pvc_for_pv_present(self._pvs[idx]):
                    self.apply_pvc(pv_name=self._pvs[idx])
                self.update_stateful_set(f'rmqlocal-{idx}', self._pvs[idx], self._nodes[idx])

    def is_rmq_configmap_present(self):
        configmaps = self._v1_apps_api.list_namespaced_config_map(namespace=self._workspace)
        exists = list(filter(lambda x: x.metadata.name == configmap_name, configmaps.items))
        return len(exists) != 0

    def is_secret_present(self, target_secret_name: str) -> bool:
        secrets = self._v1_apps_api.list_namespaced_secret(namespace=self._workspace)
        exists = list(filter(lambda x: x.metadata.name == target_secret_name, secrets.items))
        return len(exists) != 0

    def is_rmq_secret_present(self):
        return self.is_secret_present(secret_name)

    def deactivate_old_user(self, old_username):
        logger.debug("Deactivating old user...")
        podname = 'rmqlocal-0-0' if self.is_hostpath() else 'rmqlocal-0'
        self.exec_command_in_pod(pod_name=podname,
                                 exec_command=['rabbitmqctl', 'delete_user',
                                               old_username])
        logger.debug("Deactivating old user finished")

    def update_services(self):
        if self.is_hostpath():
            replicas = self._spec['rabbitmq']['replicas']
            for idx in range(0, replicas):
                # TODO configure_local_service function input parameter is not service name
                self.configure_local_service(f'rmqlocal-{idx}')
        else:
            self.configure_local_service('rmqlocal')
        self.configure_ext_service('rabbitmq')

    def reboot_pods(self, old_pods_count=None):
        if old_pods_count:
            if self._spec['rabbitmq']['replicas'] > old_pods_count:
                replicas = old_pods_count
            else:
                replicas = self._spec['rabbitmq']['replicas']
        else:
            replicas = self._spec['rabbitmq']['replicas']
        for idx in range(0, replicas):
            if self.is_hostpath():
                self.delete_ignore_not_found(self._v1_apps_api.delete_namespaced_pod, name=f'rmqlocal-{idx}-0')
            else:
                self.delete_ignore_not_found(self._v1_apps_api.delete_namespaced_pod, name=f'rmqlocal-{idx}')
                self.check_cluster_state()
                self.check_rabbit_pods_readiness()
            logger.info(f'pod {idx} rebooted successfully')
        if self.is_hostpath():
            self.check_cluster_state()

    def set_clean_pv_flag_and_delete_pods(self):
        replicas = self._spec['rabbitmq']['replicas']
        for idx in range(0, replicas):
            if self.is_hostpath():
                self.exec_command_in_pod(pod_name=f'rmqlocal-{idx}-0',
                                         exec_command=['touch', '/var/lib/rabbitmq/delete_all'])
                sleep(5)
                self.delete_ignore_not_found(self._v1_apps_api.delete_namespaced_pod, name=f'rmqlocal-{idx}-0')
            else:
                self.exec_command_in_pod(pod_name=f'rmqlocal-{idx}',
                                         exec_command=['touch', '/var/lib/rabbitmq/delete_all'])
                sleep(5)
                self.delete_ignore_not_found(self._v1_apps_api.delete_namespaced_pod, name=f'rmqlocal-{idx}')
            logger.info(f'clean pv flag in pod {idx} was set successfully')

    def apply_services(self):
        if self.is_hostpath():
            replicas = self._spec['rabbitmq']['replicas']
            for idx in range(0, replicas):
                self.configure_local_service(f'rmqlocal-{idx}')
        else:
            self.configure_local_service('rmqlocal')
        self.configure_ext_service('rabbitmq')

    def configure_local_service(self, deploymentconfigname, update=False):
        serviceports = [V1ServicePort(name='15672-tcp-local', port=15672, protocol='TCP', target_port=15672),
                        V1ServicePort(name='4369-tcp-local', port=4369, protocol='TCP', target_port=4369),
                        V1ServicePort(name='5671-tcp-local', port=5671, protocol='TCP', target_port=5671),
                        V1ServicePort(name='5672-tcp-local', port=5672, protocol='TCP', target_port=5672),
                        V1ServicePort(name='15671-tcp-local', port=15671, protocol='TCP', target_port=15671),
                        V1ServicePort(name='25672-tcp-local', port=25672, protocol='TCP', target_port=25672),
                        V1ServicePort(name='15692-tcp-local', port=15692, protocol='TCP', target_port=15692)]
        servicespec = V1ServiceSpec(cluster_ip='None', publish_not_ready_addresses=True, ports=serviceports,
                                    selector={'deploymentconfig': deploymentconfigname})
        servicename = deploymentconfigname
        if self.is_hostpath():
            servicespec = V1ServiceSpec(ports=serviceports, selector={'deploymentconfig': deploymentconfigname})
            servicename = deploymentconfigname + "-0"
        service_labels = self.get_default_labels()
        service_labels["app"] = "rmqlocal"
        service_labels["rabbitmq-app"] = deploymentconfigname
        service_labels["name"] = "rabbitmq"
        service_labels["app.kubernetes.io/name"] = "rabbitmq"
        rmqlocal_service = V1Service(api_version='v1', kind='Service',
                                     metadata=V1ObjectMeta(name=servicename,
                                                           labels=service_labels),
                                     spec=servicespec)
        if self.is_service_present(service_name=servicename):
            logger.debug("service is being patched")
            self._v1_apps_api.patch_namespaced_service(servicename, self._workspace, rmqlocal_service)
        else:
            logger.debug("service is being created")
            self._v1_apps_api.create_namespaced_service(self._workspace, rmqlocal_service)

    def get_ssl_ports(self) -> list:
        if self.is_ssl_enabled():
            ports = [
                V1ServicePort(name='5671-tcp',
                              port=5671,
                              protocol='TCP',
                              target_port=5671),
                V1ServicePort(name='15671-tcp',
                              port=15671,
                              protocol='TCP',
                              target_port=15671)
            ]
        else:
            ports = []
        return ports

    def get_non_ssl_ports(self) -> list:
        if self.is_nonencrypted_access():
            ports = [
                V1ServicePort(name='5672-tcp',
                              port=5672,
                              protocol='TCP',
                              target_port=5672),
                V1ServicePort(name='15672-tcp',
                              port=15672,
                              protocol='TCP',
                              target_port=15672)
            ]
        else:
            ports = []
        return ports

    def configure_ext_service(self, name, update=False):
        logger.info("configuring external-service")
        service_labels = self.get_default_labels()
        service_labels["app"] = "rmqlocal"
        service_labels["name"] = "rabbitmq"
        service_labels["app.kubernetes.io/name"] = "rabbitmq"
        rabbitmq_service = V1Service(api_version='v1', kind='Service',
                                     metadata=V1ObjectMeta(name=name,
                                                           labels=service_labels),
                                     spec=V1ServiceSpec(ports=[*self.get_non_ssl_ports(),
                                                               V1ServicePort(name='15692-tcp',
                                                                             port=15692,
                                                                             protocol='TCP',
                                                                             target_port=15692),
                                                               *self.get_ssl_ports()],
                                                        selector={'app': 'rmqlocal'}))
        if self.is_service_present(service_name=name):
            logger.debug("external-service is being replaced")
            self._v1_apps_api.replace_namespaced_service(name, self._workspace, rabbitmq_service)
            return
        logger.debug("external-service is being created")
        self._v1_apps_api.create_namespaced_service(self._workspace, rabbitmq_service)

    def get_replicas_from_stateful_set(self, name):
        stateful_set = self.get_stateful_set(name)
        status = stateful_set['status']
        return min(int(status.get('readyReplicas', "0")),
                   int(status.get('updatedReplicas', "0")))

    def get_existing_volumes(self, name):
        stateful_set = self.get_stateful_set(name)
        volumes = stateful_set['spec'].get('template').get('spec').get('volumes')
        return volumes

    def wait_till_replicas_count(self, name, replicas=1):
        for _ in range(1, 100):
            time.sleep(1)
            ready_replicas = self.get_replicas_from_stateful_set(name)
            if replicas == ready_replicas:
                return

    def delete_resources(self):
        # ToDo delete monitoring and nodeport
        self.delete_ignore_not_found(self._v1_apps_api.delete_namespaced_config_map, name=configmap_name)
        self.delete_ignore_not_found(self._v1_apps_api.delete_namespaced_service, name='rabbitmq')
        self.delete_ignore_not_found(self._v1_apps_api.delete_namespaced_secret, name=secret_name)
        replicas = self._spec['rabbitmq']['replicas']
        if self.is_hostpath():
            for idx in range(0, replicas):
                self.delete_ignore_not_found(self._v1_apps_api.delete_namespaced_service, name=f'rmqlocal-{idx}-0')
                self.delete_ignore_not_found(self._apps_v1_api.delete_namespaced_stateful_set, name=f'rmqlocal-{idx}')
                self.delete_ignore_not_found(self._v1_apps_api.delete_namespaced_pod, name=f'rmqlocal-{idx}-0')
                self.delete_ignore_not_found(self._v1_apps_api.delete_namespaced_persistent_volume_claim,
                                             name=f'{self._pvs[idx]}-rmq-pvc')
        else:
            self.delete_ignore_not_found(self._v1_apps_api.delete_namespaced_service, name='rmqlocal')
            self.delete_ignore_not_found(self._apps_v1_api.delete_namespaced_stateful_set, name='rmqlocal')
            for idx in range(0, replicas):
                self.delete_ignore_not_found(self._v1_apps_api.delete_namespaced_pod, name=f'rmqlocal-{idx}')
                self.delete_ignore_not_found(self._v1_apps_api.delete_namespaced_persistent_volume_claim,
                                             name=f'{vct_name}-rmqlocal-{idx}')
        # in case rabbit was downscaled or upscaled
        for pvc in self.list_rmq_pvcs():
            self.delete_ignore_not_found(self._v1_apps_api.delete_namespaced_persistent_volume_claim, pvc.metadata.name)

    def update_config(self):
        if self.is_hostpath():
            self.update_hostpath_stateful_sets()
            self.delete_hostpath_configs_after_downscaling()
        else:
            self.update_stateful_set("rmqlocal")

    def check_cluster_state(self, replicas=None):
        rabbit_helper = self._build_rabbit_helper()
        if replicas is None:
            replicas = self._spec['rabbitmq']['replicas']
        for i in range(0, 30):
            time.sleep(30)
            if rabbit_helper.is_cluster_alive(replicas):
                return
        self.update_status(
            FAILED,
            "Error",
            "RabbitMQ cluster fails to come up"
        )
        time.sleep(5)
        raise kopf.PermanentError("RabbitMQ cluster fails to come up.")

    def check_shovel_state(self, alive_percentage=0.8):
        rabbit_helper = self._build_rabbit_helper()
        return rabbit_helper.is_shovel_alive(alive_percentage)

    
    def restart_shovel_plugin(self, pod_name):
        logger.info(f"Restarting shovel plugin in pod {pod_name}...")
        output = self.exec_command_in_pod(
            pod_name=pod_name,
            exec_command = [
                "/bin/sh",
                "-c",
                """
                if rabbitmq-plugins list -E | grep -q rabbitmq_shovel; then
                    if rabbitmq-plugins disable rabbitmq_shovel rabbitmq_shovel_management 2>&1 \
                        | grep -q "The following plugins have been disabled:"; then
                        echo "plugins disabled"
                    fi
                fi
                """
]
        )
        logger.debug("Disable shovel plugin output: {}".format(output))
        if output.find('plugins disabled') == -1:
            raise RuntimeError("Failed to disable shovel plugin in pod {}".format(pod_name))
       
        time.sleep(10)
        output = self.exec_command_in_pod(
            pod_name=pod_name,
            exec_command = [
                "/bin/sh",
                "-c",
                """
                    if ! rabbitmq-plugins list -E | grep -q rabbitmq_shovel; then
                        if rabbitmq-plugins enable rabbitmq_shovel rabbitmq_shovel_management 2>&1 \
                            | grep -q "The following plugins have been enabled:"; then
                            echo "plugins enabled"
                        fi
                    fi
                """
            ]

        )
        logger.debug("Enable shovel plugin output: {}".format(output))
        if output.find('plugins enabled') == -1:
            raise RuntimeError("Failed to enable shovel plugin in pod {}".format(pod_name))
    
    def nodes_restart_shovel_plugin(self):
        if self._check_rabbit_pods_running() is False:
            raise RuntimeError("Cannot restart shovel plugin because not all RabbitMQ pods are running")
        
        logger.info("Restarting shovel plugin...")
        pods = (self.get_rabbit_pods()).items
        for pod in pods:
            pod_name = pod.metadata.name
            for attempt in range(3):
                try:
                    self.restart_shovel_plugin(pod_name)
                    logger.info(f"Successfully restarted shovel plugin in pod {pod_name}")
                    break
                except RuntimeError as e:
                    if attempt < 2:
                        logger.warning(f"Attempt {attempt + 1}/3 failed for pod {pod_name}: {e}. Retrying...")
                        time.sleep(5)
                    else:
                        logger.error(f"Failed to restart shovel plugin in pod {pod_name} after 3 attempts")
                        raise

        logger.info("Shovel plugin restarted successfully")

    def enable_feature_flags_for_pod(self, pod_name):
        logger.info("Enable RabbitMQ feature flags in pod %s", pod_name)
        output = self.exec_command_in_pod(
            pod_name=pod_name,
            exec_command=[
                "/bin/sh",
                "-c",
                """
                    if rabbitmqctl enable_feature_flag all 2>&1 \
                        | grep -q "Enabling all feature flags"; then
                        echo "success"
                    else
                        echo "failed"
                        exit 1
                    fi
                """
            ],
            request_timeout=FEATURE_FLAG_EXEC_TIMEOUT,
            read_timeout=FEATURE_FLAG_EXEC_TIMEOUT
        )
        logger.debug("Enable feature flags output: {}".format(output))
        if "failed" in output:
            raise RuntimeError(
                f"Failed to enable feature flags in pod {pod_name}"
            )

    def nodes_enable_feature_flags(self):
        if self._check_rabbit_pods_running() is False:
            raise RuntimeError("Not all RabbitMQ pods are running")
        
        pods = (self.get_rabbit_pods()).items
        for pod in pods:
            pod_name = pod.metadata.name
            try:
                self.enable_feature_flags_for_pod(pod_name)
                logger.info("Successfully enable RabbitMQ feature flags in pod %s",pod_name)
            except RuntimeError as e:
                logger.error("Failed to enable RabbitMQ feature flags in pod %s: %s", pod_name, e)
                raise RuntimeError(f"Failed to enable RabbitMQ feature flags in pod {pod_name}: {e}")

        logger.info("Feature flags are enabled successfully")

    def enable_feature_flags(self):
        pod_name = 'rmqlocal-0-0' if self.is_hostpath() else 'rmqlocal-0'
        self.exec_command_in_pod(pod_name=pod_name,
                                 exec_command=['rabbitmqctl', 'enable_feature_flag', 'all'],
                                 request_timeout=FEATURE_FLAG_EXEC_TIMEOUT,
                                 read_timeout=FEATURE_FLAG_EXEC_TIMEOUT)
        logger.info("Feature flags are enabled successfully")

    def _migration_checks_enabled(self):
        return ENABLE_MIGRATION_CHECKS in positive_values

    def prepare_version_plan(self):
        try:
            properties = load_properties(default_properties_path())
        except Exception as exc:
            return UpgradePlan(error=f"running , version file is unreadable: {exc}")
        line_error = validate_line_versions(properties["lines"])
        if line_error:
            return UpgradePlan(error=line_error)
        target = target_from_properties(properties["lines"], self._spec['rabbitmq'].get('dockerImage'))
        target_mm = parse_major_minor(target)
        if target_mm is None:
            versions, read_error = self._read_pod_versions()
            running = "" if read_error or not versions else str(min(versions))
            return UpgradePlan(
                error=f"running {running}, target version is absent",
                running=running,
                target=target,
            )
        versions, read_error = self._read_pod_versions()
        if read_error:
            return UpgradePlan(error=read_error, target=str(target_mm))
        oldest = min(versions)
        images = images_by_version(self._spec['rabbitmq'].get('intermediateImages') or [])
        return plan_upgrade(
            str(oldest),
            str(target_mm),
            properties["intermediateVersions"],
            images,
            self._spec['rabbitmq'].get('dockerImage'),
            pods_use_target_image=self._pods_use_target_image(),
        )

    def _statefulset_rabbit_image(self):
        try:
            name = 'rmqlocal-0' if self.is_hostpath() else 'rmqlocal'
            statefulset = self.get_stateful_set(name)
            containers = statefulset['spec']['template']['spec']['containers']
            return containers[0]['image']
        except Exception:
            return None

    def _rabbit_pod_names(self):
        replicas = self._spec['rabbitmq']['replicas']
        if self.is_hostpath():
            return [f'rmqlocal-{idx}-0' for idx in range(replicas)]
        return [f'rmqlocal-{idx}' for idx in range(replicas)]

    def _pod_ready_on_image(self, pod, image):
        if pod.metadata.deletion_timestamp:
            return False
        containers = pod.spec.containers or []
        if not containers or containers[0].image != image:
            return False
        statuses = pod.status.container_statuses or []
        return bool(statuses) and all(status.ready for status in statuses)

    def _pods_ready_on_image(self, image):
        found = {pod.metadata.name: pod for pod in self.get_rabbit_pods().items}
        return all(
            name in found and self._pod_ready_on_image(found[name], image)
            for name in self._rabbit_pod_names()
        )

    def _wait_until_pod_ready_on_image(self, pod_name, image):
        for _ in range(40):
            found = {pod.metadata.name: pod for pod in self.get_rabbit_pods().items}
            pod = found.get(pod_name)
            if pod and self._pod_ready_on_image(pod, image):
                logger.info("pod %s is Ready on %s", pod_name, image)
                return
            time.sleep(15)
        message = f"pod {pod_name} did not become Ready on {image}"
        self.update_status(FAILED, "Error", message)
        raise kopf.PermanentError(message)

    def _reboot_onto_image(self, image):
        for pod_name in self._rabbit_pod_names():
            found = {pod.metadata.name: pod for pod in self.get_rabbit_pods().items}
            pod = found.get(pod_name)
            if pod and self._pod_ready_on_image(pod, image):
                logger.info("pod %s already runs %s", pod_name, image)
                continue
            self.delete_ignore_not_found(self._v1_apps_api.delete_namespaced_pod, name=pod_name)
            self._wait_until_pod_ready_on_image(pod_name, image)

    def apply_version_chain(self, plan):
        try:
            for index, step in enumerate(plan.steps):
                if index > 0:
                    versions, read_error = self._read_pod_versions()
                    if read_error or not nodes_reached(versions, plan.steps[index - 1].version):
                        message = (
                            f"running {plan.running}, target {plan.target}, "
                            f"nodes have not reached {plan.steps[index - 1].version}"
                        )
                        self.update_status(FAILED, "Error", message)
                        raise kopf.PermanentError(message)
                step_image = step.image if step.intermediate else self._spec['rabbitmq'].get('dockerImage')
                if self._pods_ready_on_image(step_image):
                    logger.info("RabbitMQ pods already run %s, not restarting", step_image)
                else:
                    try:
                        self.nodes_enable_feature_flags()
                    except RuntimeError as exc:
                        message = (
                            f"running {plan.running}, target {plan.target}, "
                            f"failed to enable feature flags at {step.version}: {exc}"
                        )
                        self.update_status(FAILED, "Error", message)
                        raise kopf.PermanentError(message)
                    self._image_override = step.image if step.intermediate else None
                    self.update_config()
                    self._reboot_onto_image(step_image)
                self._wait_until_nodes_report(step.version)
        finally:
            self._image_override = None

    def _pods_use_target_image(self):
        image = self._statefulset_rabbit_image()
        return bool(image) and image == self._spec['rabbitmq'].get('dockerImage')

    def _read_one_pod_version(self, pod_name):
        exec_output = ""
        try:
            exec_output = self.exec_command_in_pod(pod_name, ['rabbitmqctl', 'version']) or ""
        except Exception:
            exec_output = ""
        parsed = resolve_pod_version(exec_output, None)
        if parsed:
            return parsed
        overview_body = ""
        try:
            user = self.get_user_from_secret()
            password = self.get_password_from_secret()
            port = "15671" if self.is_ssl_enabled() else "15672"
            scheme = "https" if self.is_ssl_enabled() else "http"
            overview_body = self.exec_command_in_pod(
                pod_name,
                ['curl', '-sf', '-k', '-u', f'{user}:{password}', f'{scheme}://127.0.0.1:{port}/api/overview'],
            ) or ""
        except Exception:
            overview_body = ""
        parsed = resolve_pod_version(exec_output, overview_body)
        if parsed:
            return parsed
        try:
            return parse_major_minor(self._build_rabbit_helper().overview_version())
        except Exception:
            return None

    def _read_pod_versions(self):
        try:
            pods = self.get_rabbit_pods().items
        except Exception:
            return [], VERSION_UNREADABLE
        if not pods:
            return [], VERSION_UNREADABLE
        versions = []
        for pod in pods:
            version = self._read_one_pod_version(pod.metadata.name)
            if version is None:
                return [], VERSION_UNREADABLE
            versions.append(version)
        return versions, None

    def _wait_until_nodes_report(self, step_version):
        self.check_cluster_state()
        for _ in range(10):
            versions, read_error = self._read_pod_versions()
            if not read_error and nodes_reached(versions, step_version):
                return
            time.sleep(15)
        message = f"nodes did not report {step_version}"
        self.update_status(FAILED, "Error", message)
        raise kopf.PermanentError(message)

    def get_target_rabbitmq_version(self):
        """Parse the target RabbitMQ version from spec.rabbitmq.dockerImage.

        Returns a (major, 99, 0) tuple when the tag is non-numeric but the major
        version can be inferred from the image name convention: names ending with
        "-<N>" (e.g. qubership-rabbitmq-image-3:main) encode major version N.
        Images without a numeric suffix (e.g. qubership-rabbitmq-image:main) are
        treated as the latest 4.x release.
        Returns None only when the version cannot be determined at all.
        """
        image = self._spec['rabbitmq'].get('dockerImage', '')
        tag = image.rsplit(':', 1)[-1] if ':' in image else image
        # Prefer an explicit version in the tag (e.g. "3.12-build", "4.0.1")
        match = re.search(r'(\d+)\.(\d+)', tag)
        if match:
            return (int(match.group(1)), int(match.group(2)), 0)
        # Fall back to image name convention:
        # "rabbitmq-image-3" in the name → RabbitMQ 3.x, otherwise → 4.x
        if 'rabbitmq-image-3' in image:
            return (3, 99, 0)
        return (4, 99, 0)

    def _target_version_at_least(self, major, minor):
        version = self.get_target_rabbitmq_version()
        if version is None:
            logger.warning(
                "Cannot determine target RabbitMQ version from image '%s'; "
                "skipping version-gated migration checks",
                self._spec['rabbitmq'].get('dockerImage', '')
            )
            return False
        return version[:2] >= (major, minor)

    def _build_rabbit_helper(self):
        if self.is_ssl_enabled():
            return RabbitHelper(self.get_user_from_secret(), self.get_password_from_secret(),
                                'https://rabbitmq.' + self._workspace + '.svc:15671', ssl=CA_CERT_PATH)
        return RabbitHelper(self.get_user_from_secret(), self.get_password_from_secret(),
                            'http://rabbitmq.' + self._workspace + '.svc:15672')

    def verify_khepri_migration(self):
        if not self._migration_checks_enabled():
            logger.info("Migration checks disabled; skipping Khepri validation")
            return
        if not self._target_version_at_least(*KHEPRI_MIN_VERSION):
            logger.info("Target RabbitMQ version is below %s; skipping Khepri validation",
                        '.'.join(map(str, KHEPRI_MIN_VERSION)))
            return

        pod_name = get_primary_rabbitmq_pod(self)
        logger.info("Verifying Khepri metadata migration on pod %s", pod_name)

        khepri_check_deadline = time.time() + 20
        khepri_retry_interval = 2
        while True:
            flags_output = self.exec_command_in_pod(
                pod_name=pod_name,
                exec_command=[
                    "/bin/sh",
                    "-c",
                    "rabbitmqctl list_feature_flags name state 2>&1 | grep '^khepri_db'"
                ],
                request_timeout=FEATURE_FLAG_EXEC_TIMEOUT,
                read_timeout=FEATURE_FLAG_EXEC_TIMEOUT
            )
            logger.info("khepri_db feature flag state: %s", flags_output.strip())
            if re.search(r'\benabled\b', flags_output):
                break
            if time.time() >= khepri_check_deadline:
                self.update_status(
                    FAILED,
                    "Error",
                    "Khepri metadata migration did not complete: khepri_db feature flag is not enabled"
                )
                raise kopf.PermanentError(
                    "Khepri metadata migration did not complete: khepri_db feature flag is not enabled.")
            logger.info("khepri_db not yet enabled, retrying in %s second(s)...", khepri_retry_interval)
            time.sleep(khepri_retry_interval)

        logger.info("Khepri metadata migration verified successfully")

    def is_nodeport_required(self):
        if 'nodePortService' in self._spec['rabbitmq']:
            if 'install' in self._spec['rabbitmq']['nodePortService']:
                return self._spec['rabbitmq']['nodePortService']['install'] in positive_values
        return False

    def configure_nodeport_service(self):
        logger.info("configuring nodeport service")
        amqpnodeport, mgmtnodeport = None, None
        if 'amqpNodePort' in self._spec['rabbitmq']['nodePortService']:
            amqpnodeport = int(self._spec['rabbitmq']['nodePortService']['amqpNodePort'])
        if 'mgmtNodePort' in self._spec['rabbitmq']['nodePortService']:
            mgmtnodeport = int(self._spec['rabbitmq']['nodePortService']['mgmtNodePort'])
        if self.is_ssl_enabled():
            ports = [V1ServicePort(name='15671-tcp',
                                   port=15671,
                                   protocol='TCP',
                                   target_port=15671,
                                   node_port=mgmtnodeport),
                     V1ServicePort(name='5671-tcp',
                                   port=5671,
                                   protocol='TCP',
                                   target_port=5671,
                                   node_port=amqpnodeport)]
        else:
            ports = [V1ServicePort(name='15672-tcp',
                                   port=15672,
                                   protocol='TCP',
                                   target_port=15672,
                                   node_port=mgmtnodeport),
                     V1ServicePort(name='5672-tcp',
                                   port=5672,
                                   protocol='TCP',
                                   target_port=5672,
                                   node_port=amqpnodeport)]
        service_labels = self.get_default_labels()
        service_labels["app"] = "rmqlocal"
        service_labels["name"] = "rabbitmq"
        service_labels["app.kubernetes.io/name"] = "rabbitmq"
        nodeport_service = V1Service(api_version='v1', kind='Service',
                                     metadata=V1ObjectMeta(name=nodeport_service_name,
                                                           labels=service_labels),
                                     spec=V1ServiceSpec(ports=ports,
                                                        external_traffic_policy="Cluster",
                                                        type="NodePort",
                                                        selector={'app': 'rmqlocal'}))
        if self.is_service_present(service_name=nodeport_service_name):
            logger.debug("nodeport service is being replaced")
            self._v1_apps_api.replace_namespaced_service(nodeport_service_name, self._workspace, nodeport_service)
        else:
            logger.debug("nodeport service is being created")
            self._v1_apps_api.create_namespaced_service(self._workspace, nodeport_service)
        return

    def scale_down_backup_daemon(self,
                                 namespace: str,
                                 name: str = 'rabbitmq-backup-daemon',
                                 attempts: int = 6,
                                 timeout: int = 10):
        logger.info("Backup Daemon scale-down started")
        scale = self._apps_v1_api.read_namespaced_deployment_scale(name, namespace)
        scale.spec.replicas = 0
        self._apps_v1_api.patch_namespaced_deployment_scale(name, namespace, scale)
        while attempts:
            dp_status = self._apps_v1_api.read_namespaced_deployment_status(name, namespace)
            status_replicas = dp_status.status.replicas
            if not status_replicas:
                logger.info("Backup Daemon scale-down completed")
                return
            attempts -= 1
            time.sleep(timeout)
        logger.info("RabbitMQ Backup Daemon was not scaled down during switchover process")

    def scale_up_backup_daemon(self,
                               namespace: str,
                               name='rabbitmq-backup-daemon',
                               attempts: int = 12,
                               timeout: int = 10):
        logger.info("Backup Daemon scale-up started")
        scale = self._apps_v1_api.read_namespaced_deployment_scale(name, namespace)
        scale.spec.replicas = 1
        self._apps_v1_api.patch_namespaced_deployment_scale(name, namespace, scale)
        full_time = attempts * timeout
        while attempts:
            time.sleep(timeout)
            dp_status = self._apps_v1_api.read_namespaced_deployment_status(name, namespace)
            available_replicas = dp_status.status.available_replicas
            if available_replicas and available_replicas == 1:
                logger.info("Backup Daemon scale-up completed")
                return
            attempts -= 1
        raise DisasterRecoveryException(message=f'RabbitMQ Backup daemon is not up after {full_time} seconds')

    def get_custom_resource(self):
        cr = self._custom_objects_api.get_namespaced_custom_object(
            group=api_group, version=cr_version,
            namespace=self._workspace,
            plural='rabbitmqservices',
            name='rabbitmq-service'
        )
        return cr

    def update_custom_resource(self, body):
        self._custom_objects_api.patch_namespaced_custom_object(
            group=api_group,
            version=cr_version,
            namespace=self._workspace,
            plural='rabbitmqservices',
            name='rabbitmq-service',
            body=body
        )

    def get_custom_resource_status(self):
        return self._custom_objects_api.get_namespaced_custom_object_status(
            group=api_group,
            version=cr_version,
            namespace=self._workspace,
            plural='rabbitmqservices',
            name='rabbitmq-service'
        )

    def update_custom_resource_status(self, body):
        self._custom_objects_api.patch_namespaced_custom_object_status(
            group=api_group,
            version=cr_version,
            namespace=self._workspace,
            plural='rabbitmqservices',
            name='rabbitmq-service',
            body=body
        )


    def initiate_status(self):
        cr_status = self.get_custom_resource_status()
        logger.info(cr_status)
        existing_status = cr_status.get('status') or {}
        if not isinstance(existing_status, dict):
            existing_status = existing_status.to_dict() if hasattr(existing_status, 'to_dict') else {}
        preserved_pvc_status = existing_status.get('pvcStatus')
        preserved_disaster_recovery_status = existing_status.get('disasterRecoveryStatus')
        in_progress = V1ComponentCondition(
            type=IN_PROGRESS,
            status=True,
            message="RabbitMQ operator started deploy process",
        )
        status = V1ComponentStatus(conditions=[in_progress])
        status_dict = status.to_dict()
        if preserved_pvc_status is not None:
            status_dict['pvcStatus'] = preserved_pvc_status
        if preserved_disaster_recovery_status is not None:
            status_dict['disasterRecoveryStatus'] = preserved_disaster_recovery_status
        cr_status['status'] = status_dict
        self.update_custom_resource_status(cr_status)

    def update_status(self, status_type, error, message):
        cr_status = self.get_custom_resource_status()
        conditions = cr_status['status']['conditions']
        new_condition = V1ComponentCondition(
            type=status_type,
            status=True,
            message=message,
            error=error,
        )
        conditions.append(new_condition)
        cr_status['status']['conditions'] = conditions
        self.update_custom_resource_status(cr_status)

    def update_disaster_recovery_status(self, mode=None, status=None, message=None):
        disaster_recovery_status = {key: value for key, value in zip(['mode', 'status', 'message'],
                                                                     [mode, status, message]) if value is not None}
        cr_status = self.get_custom_resource_status()
        status = cr_status.get('status')
        if not status:
            status = {'disasterRecoveryStatus': disaster_recovery_status}
        else:
            status['disasterRecoveryStatus'] = disaster_recovery_status
        cr_status['status'] = status
        self.update_custom_resource_status(cr_status)

    def check_backup_daemon(self, name: str = 'rabbitmq-backup-daemon') -> bool:
        backup_daemon_enabled = os.getenv("BACKUP_DAEMON_ENABLED")
        logger.debug(f'Backup daemon enabled: {backup_daemon_enabled}')
        if self._spec.get('disasterRecovery'):
            mode = self._spec.get('disasterRecovery').get('mode', None)
        else:
            mode = 'None'
        if (backup_daemon_enabled in positive_values) and mode != 'standby':
            deployment = self._apps_v1_api.read_namespaced_deployment(name=name, namespace=self._workspace)
            if deployment is not None:
                result = self._wait_backup_daemon_deployment_ready(deployment)
                logger.debug(f'Backup daemon is ready: {result}')
                return result
        return True


def with_attempts(attempts=3, timeout=10, not_found_reason='not found'):
    def decorator(func):
        def wrapper(*args, attempts=attempts, timeout=timeout, **kwargs):
            reason = None
            while attempts:
                try:
                    return func(*args, **kwargs)
                except requests.RequestException:
                    reason = None
                    attempts -= 1
                    time.sleep(timeout)
                except DisasterRecoveryException:
                    reason = not_found_reason
                    attempts -= 1
                    time.sleep(timeout)
            return reason
        return wrapper
    return decorator


def perform_backup(namespace: str, backup_daemon_auth) -> None:
    logger.info("Perform backup operation")
    backup_helper = BackupHelper(namespace=namespace, custom_url=backup_daemon_url, verify=backup_daemon_auth)
    backup_id = _perform_backup_with_retry(backup_helper)
    if backup_id is None:
        raise DisasterRecoveryException(message='can not perform full backup')
    logger.info(f"Backup was performed: {backup_id}, check job status")
    if not backup_helper.check_job_status(backup_id):
        raise DisasterRecoveryException(message='full backup was performed but was not succeeded')
    logger.info(f"Backup {backup_id} was performed successfully")


@with_attempts(attempts=3, timeout=10)
def _perform_backup_with_retry(backup_helper):
    backup_id = backup_helper.perform_full_backup()
    return backup_id


def restore_last_backup(namespace: str, region: str, no_wait: bool, backup_daemon_auth) -> None:
    logger.info("Perform restore operation")
    backup_helper = BackupHelper(namespace=namespace, custom_url=backup_daemon_url, verify=backup_daemon_auth)
    task_id = _restore_last_backup_with_retry(backup_helper, region)
    if no_wait and task_id == 'not found':
        logger.info("There is no backup from another region to restore. "
                    "Switchover process will be continued because noWait parameter is True")
        return
    if task_id is None or task_id == 'not found':
        raise DisasterRecoveryException(message='can not restore last full backup')
    logger.info(f"Backup was restored: {task_id}, check job status")
    if not backup_helper.check_job_status(task_id):
        raise DisasterRecoveryException(message='backup was restored but restore task was not succeeded')
    logger.info(f"Backup was restored successfully")

@with_attempts(attempts=3, timeout=10, not_found_reason='not found')
def _restore_last_backup_with_retry(backup_helper: BackupHelper, region: str) -> str:
    backup_id = backup_helper.get_latest_backup_id_from_another_cluster(region)
    if backup_id is None:
        raise DisasterRecoveryException(message="last backup from another region is not found")
    logger.info(f"Restore backup {backup_id}")
    task_id = backup_helper.restore(backup_id)
    return task_id


def remediate_vhost_queue_types(kub_helper, pod_name):
    logger.info("Running vhost default_queue_type remediation on pod %s", pod_name)
    remediate_vhost_queue_types = """
rabbitmqctl eval '    
lists:foreach(
  fun(VHostName) ->
    VHost = rabbit_vhost:lookup(VHostName),
    Meta = vhost:get_metadata(VHost),
    case maps:get(default_queue_type, Meta, undefined) of
      undefined ->
        rabbit_db_vhost:merge_metadata(VHostName, #{default_queue_type => <<"classic">>}),
        io:format("Set DQT for virtual host ~p (was not set)~n", [VHostName]);
      <<"undefined">> ->
        rabbit_db_vhost:merge_metadata(VHostName, #{default_queue_type => <<"classic">>}),
        io:format("Set DQT for virtual host ~p (was undefined)~n", [VHostName]);
      DQT ->
        io:format("Virtual host ~p already has DQT = ~p~n", [VHostName, DQT])
    end
  end,
  rabbit_vhost:list_names()),
ok.
'
"""
    output = kub_helper.exec_command_in_pod(
        pod_name=pod_name,
        exec_command=[
            "/bin/sh",
            "-c",
            remediate_vhost_queue_types
        ]
    )
    logger.info("Vhost remediation output: %s", output)


def remediate_queue_types(kub_helper, pod_name):
    logger.info("Running queue x-queue-type remediation on pod %s", pod_name)
    remediate_queue_types = """
rabbitmqctl eval '
lists:foreach(
  fun(Q) ->
    QName = amqqueue:get_name(Q),
    Args = amqqueue:get_arguments(Q),
    case rabbit_misc:table_lookup(Args, <<"x-queue-type">>) of
      undefined ->
        NewArgs = rabbit_misc:set_table_value(Args, <<"x-queue-type">>, longstr, <<"classic">>),
        rabbit_db_queue:update(QName, fun(Q0) -> amqqueue:set_arguments(Q0, NewArgs) end),
        io:format("Set x-queue-type for ~p to classic (was not set)~n", [QName]);
      {longstr, <<"undefined">>} ->
        NewArgs = rabbit_misc:set_table_value(Args, <<"x-queue-type">>, longstr, <<"classic">>),
        rabbit_db_queue:update(QName, fun(Q0) -> amqqueue:set_arguments(Q0, NewArgs) end),
        io:format("Set x-queue-type for ~p to classic (was undefined)~n", [QName]);
      {_Type, Val} ->
        io:format("Queue ~p already has x-queue-type = ~p~n", [QName, Val])
    end
  end,
  rabbit_amqqueue:list()),
ok.
'
"""
    output = kub_helper.exec_command_in_pod(
        pod_name=pod_name,
        exec_command=[ 
            "/bin/sh",
            "-c",
            remediate_queue_types
            ]
    )
    logger.info("Queue remediation output: %s", output)


def get_primary_rabbitmq_pod(kub_helper):
    return 'rmqlocal-0-0' if kub_helper.is_hostpath() else 'rmqlocal-0'


if os.environ.get('RABBITMQ_SET_DEFAULT_QUEUE_TYPE_CLASSIC', 'true').lower() in ('yes', 'true', 't', '1'):
    @kopf.timer(api_group, cr_version, 'rabbitmqservices', interval=86400, initial_delay=0)
    def queue_type_remediation(spec, **kwargs):
        kub_helper = KubernetesHelper(spec)
        
        pod_name = get_primary_rabbitmq_pod(kub_helper)
        if not kub_helper.check_rabbit_pods_readiness():
            logger.warning("RabbitMQ cluster is not alive. Skipping queue-type remediation.")
            return
        try:
            remediate_vhost_queue_types(kub_helper, pod_name)
        except Exception as ex:
            logger.warning("Vhost queue-type remediation failed: %s", ex)
        try:
            remediate_queue_types(kub_helper, pod_name)
        except Exception as ex:
            logger.warning("Queue x-queue-type remediation failed: %s", ex)


@kopf.on.startup()
def configure(settings: kopf.OperatorSettings, **_):
    settings.watching.server_timeout = KOPFTIMEOUT
    settings.watching.client_timeout = KOPFTIMEOUT + 60
    settings.scanning.disabled = True
    settings.posting.enabled = False
    


@kopf.timer(api_group, cr_version, 'rabbitmqservices', interval=900, initial_delay=900)
def shovel_monitoring(spec,retry,  **kwargs):
    kub_helper = KubernetesHelper(spec)
    enabled = False

    enabled = os.getenv("ENABLE_SHOVEL_MONITORING", "false").lower() in ("yes", "true", "t", "1")

    if enabled:
        if not kub_helper.check_shovel_state():
            logger.warning("Shovel monitoring detected that some shovels are not running properly. Restarting shovel plugin...")
            kub_helper.nodes_restart_shovel_plugin()
            if not kub_helper.check_shovel_state():
                logger.warning("Some shovels are not running properly after restart.")
            else:
                logger.info("All shovels are running properly after restart.")


@kopf.timer(api_group, cr_version, 'rabbitmqservices', interval=900, initial_delay=900)
def cluster_monitoring(spec, **kwargs):
    global CLUSTER_DOWN_SINCE
    enabled = os.environ.get('ENABLE_CLUSTER_RESTART', 'false').lower() in ("yes", "true", "t", "1")
    if enabled:
        kub_helper = KubernetesHelper(spec)
        threshold_seconds = int(os.getenv("CLUSTER_RESTART_THRESHOLD", "10800"))
        try:
            cluster_status = kub_helper.check_cluster_state()
            if cluster_status == "error":
                current_time = int(time.time())
                if CLUSTER_DOWN_SINCE == 0:
                    CLUSTER_DOWN_SINCE = current_time
                outage_duration = current_time - CLUSTER_DOWN_SINCE
                logger.warning(f"RabbitMQ cluster is unavailable for {outage_duration} seconds")
                if outage_duration >= threshold_seconds:
                    logger.error("RabbitMQ cluster exceeded outage threshold. Restarting cluster.")
                    kub_helper.reboot_pods()
            else:
                CLUSTER_DOWN_SINCE = 0
        except Exception as ex:
            logger.warning(f"RabbitMQ cluster monitoring failed: {ex}")

@kopf.on.resume(api_group, cr_version, 'rabbitmqservices')
def on_resume(spec, **kwargs):
    kub_helper = KubernetesHelper(spec)
    if not kub_helper.is_any_rmq_statefulset_present():
        logger.info("RabbitMQ StatefulSet is absent on resume, installing")
        on_create(spec=spec, **kwargs)
        return
    logger.info("RabbitMQ StatefulSet is present on resume, leaving the upgrade to on_update")


@kopf.on.create(api_group, cr_version, 'rabbitmqservices')
def on_create(body, meta, spec, status, **kwargs):
    kub_helper = KubernetesHelper(spec)
    with rabbit_operation():
        logger.info("New CRD is created")
        validate_spec(spec)
        kub_helper.initiate_status()
        # kopf.event(body, type='Warning', reason='SomeReason', message="Cannot do something")
        # todo create config map only when it doesn't exist or remove previous one
        # we do not need to create secret - it should be already present
        rabbit_exist_before = kub_helper.is_any_rmq_statefulset_present()
        if kub_helper.is_ipv6_enabled() and kub_helper.is_hostpath():
            kub_helper.update_status(
                FAILED,
                "Error",
                "Hostpath configuration in IPv6 environment is not supported"
            )
            time.sleep(5)
            raise kopf.PermanentError("Hostpath configuration in IPv6 environment is not supported.")
        if not kub_helper.is_rmq_secret_present():
            kub_helper.update_status(
                FAILED,
                "Error",
                "please create RabbitMQ secret"
            )
            time.sleep(5)
            raise kopf.PermanentError("please create RabbitMQ secret.")
        if not kub_helper.is_hostpath() and (kub_helper._pvs or kub_helper._nodes or kub_helper._selectors):
            kub_helper.update_status(
                FAILED,
                "Error",
                "Rabbitmq nodes, pvs or selectors must be specified only in hostpath configuration"
            )
            time.sleep(5)
            raise kopf.PermanentError("Rabbitmq nodes, pvs or selectors must be specified only in hostpath configuration.")

        storage_resize = kub_helper.check_storage_resize()
        kub_helper.apply_storage_resize(storage_resize, cycle_brokers=rabbit_exist_before)
        kub_helper.update_config()
        kub_helper.reconcile_pvc_annotations({})
        kub_helper.update_services()
        if kub_helper.is_nodeport_required():
            kub_helper.configure_nodeport_service()
        if kub_helper.is_telegraf_enabled():
            kub_helper.update_telegraf_deployment()
        if kub_helper.is_clean_rabbitmq_pvs() and rabbit_exist_before:
            kub_helper.set_clean_pv_flag_and_delete_pods()
        if not kub_helper.is_auto_reboot():
            perform_rabbit_pods_readiness_check(kub_helper)
            kub_helper.check_cluster_state()
        elif rabbit_exist_before and not kub_helper.is_clean_rabbitmq_pvs():
            kub_helper.reboot_pods()
            perform_rabbit_pods_readiness_check(kub_helper)
        else:
            perform_rabbit_pods_readiness_check(kub_helper)
        kub_helper.reconcile_pvc_annotations(
            kub_helper.get_previously_managed_pvc_annotations(kub_helper.get_custom_resource_status()))
        kub_helper.enable_feature_flags()
        kub_helper.verify_khepri_migration()
        if not kub_helper.check_backup_daemon():
            kub_helper.update_status(
                FAILED,
                "Error",
                "RabbitMQ backup daemon is not ready"
            )
            time.sleep(5)
            raise kopf.PermanentError("RabbitMQ backup daemon is not ready.")
        if not kub_helper.wait_test_result() or not kub_helper.is_run_tests():
            kub_helper.update_status(
                SUCCESSFUL,
                "None",
                "RabbitMQ service installed successfully"
            )
    if kub_helper.is_run_tests():
        logger.info("Wait running tests...")
        if kub_helper.wait_test_result():
            if kub_helper.wait_test_deployment_result():
                kub_helper.update_status(
                    SUCCESSFUL,
                    "None",
                    "RabbitMQ service installed and tested successfully"
                )
            else:
                kub_helper.update_status(
                    FAILED,
                    "Error",
                    "RabbitMQ tests failed"
                )
                time.sleep(5)
                raise kopf.PermanentError("RabbitMQ tests failed.")


def validate_spec(spec):
    pass


# @kopf.on.field(api_group, 'v1', 'rabbitmqservices', field='spec.rabbitmq.replicas')
# def update_lst(body, meta, spec, status, old, new, **kwargs):
#     print(f'Handling the FIELD = {old} -> {new}')

def spec_filter_with_excluded_field(diff, excluded_field: str) -> bool:
    events = [event for event in diff if event[1][0] == 'spec']
    for event in events:
        if event[0] == 'change' and event[1][1] == excluded_field:
            continue
        else:
            return True
    return False


def exclude_disaster_recovery_field(diff, **kwargs):
    return spec_filter_with_excluded_field(diff, 'disasterRecovery')


def change_rabbitmq_config(meta, **kwargs):
    return meta['name'] == configmap_name


def change_rabbitmq_secret(meta, diff, old, **kwargs):
    if meta.get('name') != secret_name:
        return False
    if old is None:
        return True
    return any(len(change) > 1 and change[1] in credential_change_attrs for change in diff)


def check_cluster_state(spec, v1_apps_api, namespace):
    if 'ssl_enabled' in spec['rabbitmq'] and spec['rabbitmq']['ssl_enabled']:
        rabbit_helper = RabbitHelper(get_user_from_secret(v1_apps_api, namespace), get_password_from_secret(v1_apps_api, namespace),
                                     'https://rabbitmq.' + namespace + '.svc:15671', ssl=CA_CERT_PATH)
    else:
        rabbit_helper = RabbitHelper(get_user_from_secret(v1_apps_api, namespace), get_password_from_secret(v1_apps_api, namespace),
                                     'http://rabbitmq.' + namespace + '.svc:15672')
    for i in range(0, 30):
        time.sleep(30)
        if rabbit_helper.is_cluster_alive(spec['rabbitmq']['replicas']):
            return
    time.sleep(5)
    raise kopf.PermanentError("RabbitMQ cluster fails to come up.")


def get_user_from_secret(v1_apps_api, namespace):
    v1secret = v1_apps_api.read_namespaced_secret(name=secret_name, namespace=namespace)
    return base64.b64decode(v1secret.data['user']).decode()


def get_password_from_secret(v1_apps_api, namespace):
    v1secret = v1_apps_api.read_namespaced_secret(name=secret_name, namespace=namespace)
    return base64.b64decode(v1secret.data['password']).decode()


@kopf.on.update('v1', "configmap", when=change_rabbitmq_config)
def on_update_configmap(diff, **kwargs):
    sleep(TIME_TO_WAIT_CONFIGMAP_HANDLER)
    with wait_rabbit_operation("applying configmap changes"):
        custom_objects_api = client.CustomObjectsApi()
        namespace = KubernetesHelper.get_namespace()
        cr = custom_objects_api.get_namespaced_custom_object(
            group=api_group,
            version=cr_version,
            namespace=namespace,
            plural='rabbitmqservices',
            name='rabbitmq-service'
        )

        status = cr.get('status')
        is_not_in_progress = len(status['conditions']) > 1 and any(condition.get('type') in [SUCCESSFUL, FAILED] for condition in status['conditions'])

        if is_not_in_progress:
            logger.info("rabbitmq configmap changes: %s" % diff)
            spec = cr.get('spec')
            if 'auto_reboot' in spec['rabbitmq'] and spec['rabbitmq']['auto_reboot'] is True:
                v1_apps_api = client.CoreV1Api()
                pods = v1_apps_api.list_namespaced_pod(namespace)
                for pod in pods.items:
                    if "rmqlocal" in pod.metadata.name:
                        v1_apps_api.delete_namespaced_pod(pod.metadata.name, namespace)
                        check_cluster_state(spec, v1_apps_api, namespace)
            logger.info("all pods have been rebooted")


@kopf.on.update('v1', "secret", when=change_rabbitmq_secret)
def on_update_secret(diff, **kwargs):
    sleep(TIME_TO_WAIT_SECRET_HANDLER)
    logger.info("starting changing credentials procedure")
    with wait_rabbit_operation("changing credentials"):
        custom_objects_api = client.CustomObjectsApi()
        namespace = KubernetesHelper.get_namespace()
        cr = custom_objects_api.get_namespaced_custom_object(
            group=api_group,
            version=cr_version,
            namespace=namespace,
            plural='rabbitmqservices',
            name='rabbitmq-service'
        )
        spec = cr.get('spec')
        kub_helper = KubernetesHelper(spec)
        if not kub_helper.check_rabbit_pods_readiness():
            logger.error("RabbitMQ pods are not ready, skip changing credentials")
            return
        logger.info("Rabbitmq secret changes: %s" % diff)
        kub_helper.initiate_status()
        old_username = None
        new_username = None
        for df in diff:
            if len(df) > 1 and df[1] == username_change_attr:
                old_username = base64.b64decode(df[2]).decode()
                new_username = base64.b64decode(df[3]).decode()
        if old_username != new_username and old_username is not None:
            kub_helper.deactivate_old_user(old_username)
        else:
            logger.info("changing password...")
            kub_helper.change_password()
        sleep(30)
        logger.info("rebooting all pods in rabbitmq namespace")
        v1_apps_api = client.CoreV1Api()
        pods = v1_apps_api.list_namespaced_pod(namespace)
        for pod in pods.items:
            if "rmqlocal" in pod.metadata.name:
                v1_apps_api.delete_namespaced_pod(pod.metadata.name, namespace)
                kub_helper.check_cluster_state()
        pods = v1_apps_api.list_namespaced_pod(namespace)
        for pod in pods.items:
            if "rabbitmq-backup-daemon" in pod.metadata.name:
                v1_apps_api.delete_namespaced_pod(pod.metadata.name, namespace)
        logger.info("all pods have been rebooted, changing credentials completed")
        kub_helper.update_status(SUCCESSFUL,
                                 "None",
                                 "All pods have been rebooted, changing credentials completed")


@kopf.on.update(api_group, cr_version, 'rabbitmqservices', when=exclude_disaster_recovery_field)
def on_update(body, meta, spec, status, old, new, diff, **kwargs):
    logger.info("cr changes:" + str(diff))
    print('Handling the diff')
    kub_helper = KubernetesHelper(spec)
    tests_only = False
    with rabbit_operation():
        kub_helper.initiate_status()
        rabbit_exist_before = kub_helper.is_any_rmq_statefulset_present()
        old_pods_count = kub_helper.get_rabbit_pods_count()
        version_chain_applied = False
        plan = None
        if rabbit_exist_before:
            plan = kub_helper.prepare_version_plan()
            if plan.error:
                kub_helper.update_status(FAILED, "Error", plan.error)
                time.sleep(5)
                raise kopf.PermanentError(plan.error)
        if kub_helper.is_run_tests_only() and kub_helper.is_run_tests():
            tests_only = True
        else:
            if kub_helper.is_ipv6_enabled() and kub_helper.is_hostpath():
                kub_helper.update_status(
                    FAILED,
                    "Error",
                    "Hostpath configuration in IPv6 environment is not supported"
                )
                time.sleep(5)
                raise kopf.PermanentError("Hostpath configuration in IPv6 environment is not supported.")
            if kub_helper.is_hostpath_installed() != kub_helper.is_hostpath():
                kub_helper.update_status(
                    FAILED,
                    "Error",
                    "Changing storage configuration is not allowed"
                )
                time.sleep(5)
                raise kopf.PermanentError("Changing storage configuration is not allowed.")
            # TODO validate that user or secret cookie weren't changed
            if not kub_helper.is_hostpath() and (kub_helper._pvs or kub_helper._nodes or kub_helper._selectors):
                kub_helper.update_status(
                    FAILED,
                    "Error",
                    "Rabbitmq nodes, pvs or selectors must be specified only in hostpath configuration"
                )
                time.sleep(5)
                raise kopf.PermanentError("Rabbitmq nodes, pvs or selectors must be specified only in hostpath configuration.")
            storage_resize = kub_helper.check_storage_resize()
            kub_helper.apply_storage_resize(storage_resize, cycle_brokers=rabbit_exist_before)
            if plan and plan.steps:
                kub_helper.apply_version_chain(plan)
                version_chain_applied = True
            elif rabbit_exist_before:
                try:
                    logger.info("Existing RabbitMQ detected – enabling feature flags before upgrade")
                    kub_helper.nodes_enable_feature_flags()
                except RuntimeError:
                    kub_helper.update_status(
                        FAILED,
                        "Error",
                        "RabbitMQ upgrade failed: failed to enable all feature flags"
                    )
                    raise kopf.PermanentError("RabbitMQ upgrade failed.")
            kub_helper.update_config()
            kub_helper.reconcile_pvc_annotations(kub_helper.get_previously_managed_pvc_annotations(old))
            kub_helper.update_services()
            if kub_helper.is_nodeport_required():
                kub_helper.configure_nodeport_service()
            # kub_helper.check_cluster_state()
            if kub_helper.is_telegraf_enabled():
                kub_helper.update_telegraf_deployment()
            if kub_helper.is_clean_rabbitmq_pvs():
                kub_helper.set_clean_pv_flag_and_delete_pods()
            if version_chain_applied:
                perform_rabbit_pods_readiness_check(kub_helper)
            elif not kub_helper.is_auto_reboot():
                perform_rabbit_pods_readiness_check(kub_helper)
                kub_helper.check_cluster_state()
            elif not kub_helper.is_clean_rabbitmq_pvs():
                kub_helper.reboot_pods(old_pods_count)
                perform_rabbit_pods_readiness_check(kub_helper)
            else:
                perform_rabbit_pods_readiness_check(kub_helper)
            kub_helper.reconcile_pvc_annotations(
                kub_helper.get_previously_managed_pvc_annotations(kub_helper.get_custom_resource_status()))
            kub_helper.enable_feature_flags()
            old_image = old.get('spec', {}).get('rabbitmq', {}).get('dockerImage', '')
            if rabbit_exist_before and old_image != spec.get('rabbitmq', {}).get('dockerImage', ''):
                kub_helper.verify_khepri_migration()
            pprint.pprint(list(diff))
            if not kub_helper.check_backup_daemon():
                kub_helper.update_status(
                    FAILED,
                    "Error",
                    "RabbitMQ backup daemon is not ready"
                )
                time.sleep(5)
                raise kopf.PermanentError("RabbitMQ backup daemon is not ready.")
            if not kub_helper.wait_test_result() or not kub_helper.is_run_tests():
                kub_helper.update_status(
                    SUCCESSFUL,
                    "None",
                    "RabbitMQ service updated successfully"
                )
    if tests_only:
        logger.info("Wait running tests...")
        if not kub_helper.wait_test_result():
            kub_helper.update_status(
                SUCCESSFUL,
                "None",
                "RabbitMQ service updated successfully"
            )
        else:
            if kub_helper.wait_test_deployment_result():
                kub_helper.update_status(
                    SUCCESSFUL,
                    "None",
                    "RabbitMQ service updated and tested successfully"
                )
            else:
                kub_helper.update_status(
                    FAILED,
                    "Error",
                    "RabbitMQ tests failed"
                )
                time.sleep(5)
                raise kopf.PermanentError(
                    "RabbitMQ tests failed.")
        return
    if kub_helper.is_run_tests():
        logger.info("running tests...")
        if kub_helper.wait_test_result():
            if kub_helper.wait_test_deployment_result():
                kub_helper.update_status(
                    SUCCESSFUL,
                    "None",
                    "RabbitMQ service updated and tested successfully"
                )
            else:
                kub_helper.update_status(
                    FAILED,
                    "Error",
                    "RabbitMQ tests failed"
                )
                time.sleep(5)
                raise kopf.PermanentError("RabbitMQ tests failed.")


def perform_rabbit_pods_readiness_check(kub_helper: KubernetesHelper):
    if not kub_helper.check_rabbit_pods_readiness():
        kub_helper.update_status(
            FAILED,
            "Error",
            "RabbitMQ pods are not ready"
        )
        time.sleep(5)
        raise kopf.PermanentError("RabbitMQ pods are not ready")
    else:
        logger.info("RabbitMQ pods are ready")


@kopf.on.delete(api_group, cr_version, 'rabbitmqservices', optional=optional_delete)
def on_delete(spec, **kwargs):
    kub_helper = KubernetesHelper(spec)
    logger.info("Deleting crd")
    kub_helper.delete_resources()


def force_remove_finalizers_on_shutdown():
    watch_namespace = KubernetesHelper.get_namespace()
    custom_api = client.CustomObjectsApi(k8s_client)
    try:
        cr = custom_api.get_namespaced_custom_object(
            group=api_group, version=cr_version, namespace=watch_namespace,
            plural='rabbitmqservices', name='rabbitmq-service'
        )
    except ApiException as e:
        if e.status == 404:
            logger.info("RabbitMQ Service CR not found during shutdown, nothing to clean up")
        else:
            logger.warning(f"Could not read RabbitMQ Service CR during shutdown: {e}")
        return
    if not cr.get('metadata', {}).get('finalizers'):
        logger.info("No finalizers present on RabbitMQ Service CR, nothing to remove on shutdown")
        return
    logger.info("Operator is shutting down — removing finalizers from RabbitMQ Service CR")
    try:
        custom_api.patch_namespaced_custom_object(
            group=api_group, version=cr_version, namespace=watch_namespace,
            plural='rabbitmqservices', name='rabbitmq-service',
            body={'metadata': {'finalizers': []}}
        )
        logger.info("Finalizers removed from RabbitMQ Service CR")
    except Exception as e:
        logger.warning(f"Could not remove finalizers during shutdown: {e}")


@kopf.on.cleanup()
def on_operator_cleanup(logger,**kwargs):
    # On operator pod shutdown, strip finalizers from the CR so it is not left stuck
    # in Terminating when the operator is gone. The operator re-adds the finalizer on
    # the next startup, so this is safe for normal restarts.
    if k8s_client is None:
        logger.warning("Kubernetes client is not initialized, cannot remove finalizers on shutdown")
        return
    force_remove_finalizers_on_shutdown()


def switchover_annotation_changed(diff, logger, **kwargs):
    for event in diff:
        if event[0] == 'change' \
                and event[1][0] == 'metadata' \
                and event[1][1] == 'annotations' \
                and event[1][2] == 'switchoverRetry':
            return True
    logger.debug("switchover_annotation_changed filter with False")
    return False


@kopf.on.update(api_group,
                cr_version,
                'rabbitmqservices',
                field='metadata.annotations.switchoverRetry',
                old=kopf.ABSENT,
                new=kopf.PRESENT)
@kopf.on.update(api_group, cr_version, 'rabbitmqservices', when=switchover_annotation_changed)
@kopf.on.field(api_group, cr_version, 'rabbitmqservices', field='spec.disasterRecovery.mode')
def set_disaster_recovery_state(spec, status, namespace, diff, **kwargs):
    mode = spec.get('disasterRecovery').get('mode', None)
    if mode is None:
        raise kopf.PermanentError("disaster recovery mode is not specified")
    no_wait: bool = spec.get('disasterRecovery').get('noWait', False)
    status_mode = status.get('disasterRecoveryStatus', None)
    if status_mode is not None:
        status_mode = status_mode.get('mode', None)
    kub_helper = KubernetesHelper(spec)
    kub_helper.update_disaster_recovery_status(mode=mode,
                                               status="running",
                                               message="The switchover process for RabbitMQ Service has been started")

    status = "done"
    message = "replication has finished successfully" if status_mode is not None else "success installation"
    try:
        logger.info(f"Start switchover with mode: {mode} and no-wait: {no_wait}, current status mode is: {status_mode}")
        if mode == 'standby' or mode == 'disable':
            if status_mode is not None and status_mode != 'disable' and status_mode != 'standby':
                perform_backup(namespace, kub_helper.get_backup_daemon_auth())
            kub_helper.scale_down_backup_daemon(namespace)

        if mode == 'active':
            kub_helper.scale_up_backup_daemon(namespace)
            if status_mode is not None:
                region = dev_region if dev_region else spec.get('disasterRecovery').get('region', None)
                restore_last_backup(namespace, region, no_wait, kub_helper.get_backup_daemon_auth())
                logger.info("Switchover finished successfully")
    except DisasterRecoveryException as e:
        status = "failed"
        message = e.message
        logger.error(f"Switchover failed: {message}")
    except Exception as e:
        status = "failed"
        message = e.__str__()
        logger.error(f"Switchover failed: {message}")
    kub_helper.update_disaster_recovery_status(mode=mode, status=status, message=message)

