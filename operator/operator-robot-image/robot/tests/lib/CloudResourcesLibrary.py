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

import time
import urllib3
from robot.api import logger
import base64
import os
from PlatformLibrary import PlatformLibrary
from kubernetes import client as client, config as k8s_config
from kubernetes.client import V1ObjectMeta, V1Secret

try:
    k8s_config.load_incluster_config()
    k8s_client = client.ApiClient()
except k8s_config.ConfigException as e:
    k8s_client = k8s_config.new_client_from_config()

secret_name = 'rabbitmq-default-secret'
cr_version = "v2"


class CloudResourcesLibrary(object):

    def __init__(self, managed_by_operator="true"):

        urllib3.disable_warnings()
        self._api_client = k8s_client
        self.k8s_lib = PlatformLibrary(managed_by_operator)
        self.namespace = os.environ.get("NAMESPACE")
        self._v1_apps_api = client.CoreV1Api(self._api_client)
        self._custom_objects_api = client.CustomObjectsApi(self._api_client)

    def change_rabbitmq_password_with_operator(self, username, password):
        secret = self.k8s_lib.get_secret(secret_name, self.namespace)

        secret.data['user'] = base64.b64encode(username.encode()).decode()
        secret.data['password'] = base64.b64encode(password.encode()).decode()

        self._v1_apps_api.patch_namespaced_secret(name=secret_name, namespace=self.namespace, body=secret)

    _CREDENTIALS_DONE = 'All pods have been rebooted, changing credentials completed'

    def reset_credentials_rollout_watch(self):
        self._credentials_rollout_seen_reset = False

    def credentials_rollout_finished(self):
        conditions = (self.get_custom_resource().get('status') or {}).get('conditions') or []
        types = [condition.get('type') for condition in conditions if isinstance(condition, dict)]
        done = any(
            isinstance(condition, dict) and condition.get('message') == self._CREDENTIALS_DONE
            for condition in conditions
        )
        if not getattr(self, '_credentials_rollout_seen_reset', False):
            if types == ['In progress']:
                self._credentials_rollout_seen_reset = True
            else:
                raise Exception('operator has not started the credential rollout yet')
        if not done:
            raise Exception('operator has not finished rebooting pods')
        return True

    def get_custom_resource(self):
        return self.k8s_lib.get_namespaced_custom_object_status(
            group='netcracker.com',
            version=cr_version,
            namespace=self.namespace,
            plural='rabbitmqservices',
            name='rabbitmq-service'
        )

    def set_secret_change_field(self, secret_change):
        cr = self.get_custom_resource()
        if 'spec' not in cr:
            cr['spec'] = {}
        if 'rabbitmq' not in cr['spec']:
            cr['spec']['rabbitmq'] = {}
        cr['spec']['rabbitmq']['secret_change'] = secret_change
        self.update_custom_resource(cr)

    def update_custom_resource(self, body):

        self._custom_objects_api.patch_namespaced_custom_object(
            group='netcracker.com',
            version=cr_version,
            namespace=self.namespace,
            plural='rabbitmqservices',
            name='rabbitmq-service',
            body=body
        )

    def get_secret_change_value(self):
        cr = self.get_custom_resource()
        return cr.get('spec', {}).get('rabbitmq', {}).get('secret_change', '')

    def normalize_exec_stderr(self, error):
        if error in (None, 'None', ''):
            return ''
        remaining = []
        skipping_curl_progress = False
        for line in str(error).splitlines():
            if '% Total' in line and 'Xferd' in line:
                skipping_curl_progress = True
                continue
            if skipping_curl_progress:
                stripped = line.strip()
                if not stripped or 'Dload' in line:
                    continue
                if stripped[0].isdigit():
                    continue
                skipping_curl_progress = False
            remaining.append(line)
        return '\n'.join(remaining).strip()

    def get_password_from_secret(self, secret):

        return str(base64.b64decode(secret.data.get('password')), 'utf-8')

    def get_user_from_secret(self, secret):

        return str(base64.b64decode(secret.data.get('user')), 'utf-8')

    def get_stateful_sets(self):

        return self.k8s_lib.get_stateful_set_names_by_label(
            namespace=self.namespace,
            label_value='rmqlocal',
            label_name='app'
        )

    def is_statefulset_single(self, statefulsets):

        if 'rmqlocal-' in statefulsets[0]:
                return False
        elif 'rmqlocal' == statefulsets[0]:
                return True

    def get_pods_by_mask(self, pods: list, mask: str):

        masked_pods = []
        for pod in pods:
            if mask in pod.metadata.name:
                masked_pods.append(pod.metadata.name)
        return masked_pods

    def get_rabbitmq_ready_replicas(self):

        statefulsets = self.get_stateful_sets()
        sum = 0
        for ss in statefulsets:
            replicas = self.k8s_lib.get_stateful_set_ready_replicas_count(ss, self.namespace)
            if replicas is None:
                time.sleep(15)
                replicas = self.k8s_lib.get_stateful_set_ready_replicas_count(ss, self.namespace)
            sum += replicas
        return sum

    def get_rabbitmq_replicas(self):

        statefulsets = self.get_stateful_sets()
        status = self.is_statefulset_single(statefulsets)
        if status:
            replicas = self.k8s_lib.get_stateful_set_replicas_count(
                statefulsets[0],
                self.namespace
            )
            return replicas
        else:
            sum = 0
            for ss in statefulsets:
                replicas = self.k8s_lib.get_stateful_set_replicas_count(ss, self.namespace)
                if replicas is None:
                    time.sleep(8)
                    replicas = self.k8s_lib.get_stateful_set_replicas_count(ss, self.namespace)
                sum += replicas
            return sum

    def change_rabbitmq_password_with_function(
            self,
            pod_name: str,
            new_password: str
    ):

        command = ['/bin/sh', '-c', 'change_password  $RABBITMQ_DEFAULT_USER ' + str(new_password)]
        resp, error = self.k8s_lib.execute_command_in_pod(
            name=pod_name,
            namespace=self.namespace,
            command=command,
            shell='/bin/sh'
        )
        time.sleep(10)
        return resp, error

    def force_kill(self, pod_name: str):

        self.k8s_lib.delete_pod_by_pod_name(
            name=pod_name,
            namespace=self.namespace
        )

    def force_kill_all_pods(self, pod_names: list, order: str):

        if order == 'at_once':
            pod_name = self.get_random_pod(pod_names)
            self.force_kill(pod_name)
            return

        elif order not in ['asc', 'desc', 'part']:
            raise ValueError(order)

        pod_names = sorted(pod_names)

        logger.debug(f'Sorted pod names: {pod_names}')

        if order == 'desc':
            pod_names = list(reversed(pod_names))
        elif order == 'part':
            pod_names = pod_names[:1]

        for pod_name in pod_names:
            self.force_kill(pod_name)
            time.sleep(60)

    def get_number_of_statefulsets(self, app_label=''):

        label_selector = ''
        if app_label:
            label_selector = f'app={app_label}'

        return len(
            self.k8s_lib.list_namespaced_stateful_set(
                namespace=self._os_workspace,
                label_selector=label_selector).items
        )

    def check_number_of_statefulsets(self, expected_number, app_label=''):

        number_of_statefulsets = self.get_number_of_statefulsets(app_label)
        if number_of_statefulsets != expected_number:
            raise Exception(
                f'Expected {expected_number} statfulsets,'
                f'but got {number_of_statefulsets}'
            )

    def get_random_pod(self, pod_names: list):

        return pod_names[len(pod_names) - 1]

    def start_node(self, pod_name: str):

        command = 'rabbitmqctl start_app'
        return self.k8s_lib.execute_command_in_pod(
            name=pod_name,
            namespace=self.namespace,
            command=command,
            shell='/bin/sh'
        )

    def stop_node(self, pod_name: str):

        command = 'rabbitmqctl stop_app'
        return self.k8s_lib.execute_command_in_pod(
            name=pod_name,
            namespace=self.namespace,
            command=command,
            shell='/bin/sh'
        )

    def set_policy_ha_all(self, pod_name: str, vhost: str):

        command = 'rabbitmqctl set_policy --vhost ' + vhost + \
                  ' ha-all \".*\" \'{"ha-mode":"all","ha-sync-mode":"automatic"}\''

        return self.k8s_lib.execute_command_in_pod(
            name=pod_name,
            namespace=self.namespace,
            command=command,
            shell='/bin/sh'
        )

    def kill_pod_multiple_times(self, pod_name: str, kill_number: int, period: int):

        for i in range(kill_number):
            self.force_kill(pod_name)
            time.sleep(period)

    def get_enabled_plugins(self) -> str:
        config_map = self._v1_apps_api.read_namespaced_config_map(
            name='rabbitmq-config',
            namespace=self.namespace
        )
        return config_map.data.get('enabled_plugins', '')

    def set_enabled_plugins(self, enabled_plugins: str):
        self._v1_apps_api.patch_namespaced_config_map(
            name='rabbitmq-config',
            namespace=self.namespace,
            body={'data': {'enabled_plugins': enabled_plugins}}
        )

    def remove_plugin_from_enabled_plugins(self, plugin_name: str) -> str:
        original = self.get_enabled_plugins()
        self.set_enabled_plugins(self._without_plugin(original, plugin_name))
        return original

    def restart_all_rabbit_pods(self, pod_names: list):
        for pod_name in pod_names:
            self.force_kill(pod_name)

    @staticmethod
    def _without_plugin(enabled_plugins: str, plugin_name: str) -> str:
        content = enabled_plugins.strip()
        if content.endswith('.'):
            content = content[:-1].strip()
        if content.startswith('[') and content.endswith(']'):
            content = content[1:-1]
        plugins = [plugin.strip() for plugin in content.split(',') if plugin.strip()]
        plugins = [plugin for plugin in plugins if plugin != plugin_name]
        return f"[{','.join(plugins)}]."

    def get_rabbitmq_storage(self) -> str:
        return self.get_custom_resource()['spec']['rabbitmq']['resources']['storage']

    def set_rabbitmq_storage(self, storage: str):
        self.update_custom_resource({'spec': {'rabbitmq': {'resources': {'storage': storage}}}})

    def get_pvc_resize_skip_reason(self) -> str:
        spec = self.get_custom_resource().get('spec') or {}
        if str((spec.get('rabbitmq') or {}).get('hostpath_configuration')).lower() == 'true':
            return 'PVC resize is not supported for hostpath configuration'
        if str((spec.get('tests') or {}).get('waitTestResultOnJob')).lower() == 'true':
            return 'operator blocks on test results (tests.waitTestResultOnJob), CR changes made by tests are not reconciled'
        return ''

    @staticmethod
    def equivalent_storage(storage: str) -> str:
        """Same size written as bare bytes (1024Mi -> 1073741824): changes the CR, not the storage size.
        Returns an empty string when the value is not an integer with a binary suffix."""
        factors = {'Ki': 1024, 'Mi': 1024 ** 2, 'Gi': 1024 ** 3, 'Ti': 1024 ** 4}
        number, suffix = str(storage)[:-2], str(storage)[-2:]
        if suffix in factors and number.isdigit():
            return str(int(number) * factors[suffix])
        return ''

    def is_auto_reboot_enabled(self) -> bool:
        spec = self.get_custom_resource().get('spec') or {}
        return str((spec.get('rabbitmq') or {}).get('auto_reboot')).lower() == 'true'

    def _cr_conditions(self) -> list:
        conditions = (self.get_custom_resource().get('status') or {}).get('conditions') or []
        return [condition for condition in conditions if isinstance(condition, dict)]

    def get_failed_condition_message(self, prefix: str) -> str:
        for condition in self._cr_conditions():
            if condition.get('type') == 'Failed' and str(condition.get('message', '')).startswith(prefix):
                return condition['message']
        raise Exception(f'no Failed condition starting with "{prefix}" yet')

    def reset_reconcile_watch(self):
        self._reconcile_seen_start = False

    def reconcile_finished(self) -> str:
        """Raises until the operator has started and finished a reconcile; returns the final condition type."""
        conditions = self._cr_conditions()
        types = [condition.get('type') for condition in conditions]
        if not getattr(self, '_reconcile_seen_start', False):
            if types == ['In progress']:
                self._reconcile_seen_start = True
            raise Exception('operator has not started reconciling the CR change yet')
        if not types or types[-1] not in ('Successful', 'Failed'):
            raise Exception('operator has not finished reconciling the CR change yet')
        return types[-1]

    def get_rabbit_pods_state(self) -> dict:
        """Maps each RabbitMQ pod name to its UID and total container restart count."""
        pods = self._v1_apps_api.list_namespaced_pod(self.namespace, label_selector='app=rmqlocal').items
        return {pod.metadata.name: f'{pod.metadata.uid}/'
                                   f'{sum(s.restart_count for s in pod.status.container_statuses or [])}'
                for pod in pods}

    def get_data_volume_sizes(self, pod_names: list) -> dict:
        """Maps each pod to the size in KiB of the filesystem mounted at /var/lib/rabbitmq (the RabbitMQ PVC)."""
        sizes = {}
        for pod_name in pod_names:
            resp, error = self.k8s_lib.execute_command_in_pod(
                name=pod_name,
                namespace=self.namespace,
                command="df -Pk /var/lib/rabbitmq | tail -1 | awk '{print $2}'",
                shell='/bin/sh'
            )
            sizes[pod_name] = int(str(resp).strip())
        return sizes
