# Component Overview

### Operator architecture

```text
RabbitMQ namespace
  Helm release ──► rabbitmq-operator (kopf) ──watches──► RabbitMQService CR rabbitmq-service
                         │ creates / reconciles
                         ▼
  StatefulSet rmqlocal ──► pods rmqlocal-N, PVCs default-vct-name-rmqlocal-N
  Service rabbitmq (clients :5672 / :15672) · headless Service rmqlocal (node names)
  ServiceMonitor rabbitmq-service-monitor ──► :15692 rabbitmq_prometheus
  optional: rabbitmq-backup-daemon (definitions backup, DR) · telegraf (external RabbitMQ only)
```

Key components:

- `rabbitmq-operator` (kopf) — Deployment that reconciles CR
  `rabbitmq-service`. With DR enabled it also serves `/healthz` and
  `/sitemanager` behind Service `rabbitmq-disaster-recovery`.
- StatefulSet `rmqlocal` (in hostpath mode one StatefulSet
  `rmqlocal-N` per node), Service `rabbitmq` for clients, and headless
  Service `rmqlocal` for node names.
- `rabbitmq-backup-daemon` — definitions backup and restore, DR
  replication.
- Monitoring — the `rabbitmq_prometheus` plugin scraped by
  ServiceMonitor `rabbitmq-service-monitor`. Telegraf is used only for
  an external RabbitMQ.
- Helm hook Jobs — `rabbitmq-operator-rollout` (`pre-upgrade`) and
  Status Provisioner `rabbitmq-status-provisioner`
  (`post-install,post-upgrade`).

Behaviour that drives most failures:

- The **operator**, not Helm, creates the StatefulSet and Services.
  Helm renders the CR, ConfigMap `rabbitmq-config`, and the secrets.
  Operator code: `operator/src/handler.py`.
- Default mode uses `rabbit_peer_discovery_k8s`. Node names are
  `rabbit@rmqlocal-N.rmqlocal.<namespace>.svc.cluster.local`, so
  clustering needs Kubernetes API access from the pod and working DNS.
- Hostpath mode (`rabbitmq.hostpath_configuration: true`) creates one
  StatefulSet `rmqlocal-N` per node. Pods are `rmqlocal-N-0`, peer
  discovery is `classic_config`, and pods are pinned to node hostnames.
- The StatefulSet update strategy is **OnDelete**. A changed parameter
  reaches running pods only with `rabbitmq.auto_reboot: true` (the
  operator restarts pods one at a time and checks the cluster) or after
  the pods are deleted.
- Cluster formation runs only on the **first** start of a node. The
  marker is `/var/lib/rabbitmq/started_at_least_once`. Until it exists,
  probes wait for a quorum of online nodes, and preStop **deletes
  `/var/lib/rabbitmq/*`** when the pod stops.
- Probes after the first start: liveness runs `check_running` and
  `check_local_alarms`; readiness adds `check_virtual_hosts`. An active
  memory/disk alarm therefore restarts the pod, and a down vhost keeps
  it NotReady.

### Critical configuration paths

Chart: `operator/charts/helm/rabbitmq` — defaults in `values.yaml`,
manifests in `templates/`, CRD in `crds/crd.yaml`.

#### Important deployment parameters

| Parameter | Default | Meaning |
| --- | --- | --- |
| `rabbitmq.replicas` | `3` | Cluster size; also picks the default partition handling. |
| `rabbitmq.cluster_partition_handling` | `""` | Empty → `autoheal` below 3 replicas, `pause_minority` from 3. |
| `rabbitmq.auto_reboot` | `false` | Roll pods one at a time after a config change. |
| `rabbitmq.resources` | cpu `1`, memory `2Gi` (requests = limits), storage `1024Mi` | Pod resources and PVC size. |
| `rabbitmq.custom_params.rabbitmq_vm_memory_high_watermark` | `80%` | Memory alarm threshold, share of the memory limit. |
| `rabbitmq.custom_params.rabbitmq_cluster_name` | `rabbitmq` | `rabbitmq_cluster` label that the alerts match. |
| `rabbitmq.hostpath_configuration` | `false` | Hostpath mode. Never change it on upgrade. |
| `rabbitmq.clean_rabbitmq_pvs` | `false` | **Wipes all data** (messages, queues, users, vhosts) on upgrade. |
| `rabbitmq.fsGroup` / `rabbitmq.runAsUser` | unset | Ownership of files on the PV. |
| `rabbitmq.deleteStatefulSetOnForbiddenUpdate` | `true` | Orphan-delete and recreate `rmqlocal` on immutable-field changes. |
| `rabbitmq.perQueueMetrics` | unset | Per-queue metrics; can drastically increase resource usage. |
| `rabbitmq.customConfigProperties` | `[deprecated_features.permit.transient_nonexcl_queues = true]` | Extra `rabbitmq.conf` lines. Replacing the list drops the default line. |
| `rabbitmq.queueMigration.enabled` | `false` | Enables the CMQ → quorum queue migration plugin (3.13, Mnesia only). |
| `MONITORING_ENABLED` / `rabbitmqPrometheusMonitoring` | unset | Enables the `rabbitmq_prometheus` plugin. Without it every alert is `NoMetrics`. |
| `disasterRecovery.mode` | `""` | `active`, `standby`, or `disabled`. |

`rabbitmq.clean_rabbitmq_pvs`, `rabbitmq.fsGroup`,
`rabbitmq.runAsUser`, `rabbitmq.perQueueMetrics`,
`MONITORING_ENABLED`, `rabbitmqPrometheusMonitoring`, and
`disasterRecovery.mode` have no entry in `values.yaml`; the defaults
above come from `templates/cr.yaml`, `templates/_helpers.tpl`, and
`templates/rabbitmq_per_object_service_monitor.yaml`.

#### Secrets

| Secret | Content |
| --- | --- |
| `rabbitmq-default-secret` | `user`, `password`, `rmqcookie` (Erlang cookie). Projected into pods at `/etc/secrets/rabbitmq-pod-secrets`. |
| `rabbitmq-tls-secret` | `tls.crt`, `tls.key`, `ca.crt`, mounted at `/tls`. |
| `rabbitmq-monitoring` | Monitoring pod settings. |

A change to `user` / `password` in `rabbitmq-default-secret` makes the
operator change the password (or delete the old user), then restart
every `rmqlocal` pod one at a time. It is skipped with
`RabbitMQ pods are not ready, skip changing credentials` if any pod is
not ready. The default user is the break-glass administrator and must
not be deleted.

#### Helm value paths for engine settings

There is no `CUSTOM_PARAMS` deployer variable and no `RABBITMQ_*`
environment knob for broker tuning in this chart. Helm renders
`rabbitmq.conf` and `advanced.config` into ConfigMap `rabbitmq-config`
(`operator/charts/helm/rabbitmq/templates/rabbitmq-configmap.yaml`)
from these values:

| Setting | Value path | Rendered as |
| --- | --- | --- |
| Memory alarm threshold | `rabbitmq.custom_params.rabbitmq_vm_memory_high_watermark` (`80%`) | `vm_memory_high_watermark.relative = 0.80` |
| Memory the broker sees | `rabbitmq.resources.limits.memory` (`2Gi`) | `total_memory_available_override_value = 2000MiB` |
| Cluster name / alert label | `rabbitmq.custom_params.rabbitmq_cluster_name` | `cluster_name` |
| Partition handling | `rabbitmq.cluster_partition_handling` | `cluster_partition_handling` |
| Default queue type | `rabbitmq.setDefaultQueueTypeClassic` (`true`) | `default_queue_type = classic` + daily vhost remediation |
| Plugins | `rabbitmq.enabledPlugins` (list) | `enabled_plugins` |
| Any other `rabbitmq.conf` key | `rabbitmq.customConfigProperties` (list of `key = value` lines) | appended verbatim |
| `advanced.config` terms | `rabbitmq.customAdvancedProperties` (list of Erlang terms) | joined into `advanced.config` |
| Container env | `rabbitmq.environmentVariables` (list of `NAME=value`) | pod env |

Template traps (verified with `helm template`):

- The watermark helper keeps the **first two characters** and prefixes
  `0.`. Only a two-digit `NN%` from `10%` to `99%` is valid: `5%` renders
  `0.5%` (boot fails), `100%` renders `0.10`, `0.4` renders `0.0.`, and
  absolute values such as `1GB` are not supported.
- The memory helper mishandles fractional `G`/`Gi`: `1.5Gi` renders
  `500MiB`. Use whole `Gi` or `Mi` (`3072Mi`). Whole `Gi` is rendered as
  `N000MiB`, slightly below the real limit.
- `environmentVariables` entries are split on `=`; an entry with more
  than one `=` is dropped with only an operator log error.
- The image entrypoint exits with code 1 when any deprecated variable
  is set: `RABBITMQ_VM_MEMORY_HIGH_WATERMARK`, `RABBITMQ_DEFAULT_USER_FILE`,
  `RABBITMQ_DEFAULT_PASS_FILE`, `RABBITMQ_SSL_*`,
  `RABBITMQ_MANAGEMENT_SSL_*` (`rabbitmq-docker/docker-entrypoint.sh`).
- An unknown or misspelled `customConfigProperties` key makes the node
  fail to boot. Changes reach pods only after restart (OnDelete).

#### Queue types and plugins
- With `rabbitmq.setDefaultQueueTypeClassic: true`, the operator sets
  `classic` daily on vhosts whose default queue type is missing or
  `undefined`. Set it to `false` only when the cluster intentionally
  defaults to quorum or stream queues.
- Shovel is always enabled. Federation and other plugins need
  `rabbitmq.enabledPlugins`. Upstreams, shovels, and policies are
  runtime definitions owned by the application team — the operator does
  not create or revert them.
