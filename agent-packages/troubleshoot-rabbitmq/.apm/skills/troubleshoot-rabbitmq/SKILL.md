---
name: troubleshoot-rabbitmq
description: RabbitMQ — operational guidance, common failure modes, and Helm value paths for `rabbitmq.conf`-equivalent settings via the THIRDPARTY.Platform.Services / RabbitMQ operator. Load when the ticket touches a RabbitMQ cluster, vhost / queue / exchange behaviour, memory / disk-alarm watermarks, HiPE compilation, mirrored / quorum queues, or an `RABBITMQ_*` runtime env knob.
---

# Troubleshoot RabbitMQ

Use this skill when investigating issues related to:

- **rabbitmq-operator** — kopf reconcile, CR `RabbitMQService`,
  `PermanentError`.
- **Cluster formation and partitions** — peer discovery,
  `pause_minority` / `autoheal`.
- **Resource alarms** — memory/disk alarm, `OOMKilled`, blocked
  publishers.
- **Storage** — PVC full, NFS `einval`, hostpath mode, disk failure on
  one node.
- **Data integrity** — queue index/message corruption, vhost recovery
  file.
- **Pod lifecycle** — readiness/liveness, OnDelete, `auto_reboot`.
- **Security** — `rabbitmq-default-secret`, password change,
  `.erlang.cookie`, TLS.
- **Monitoring** — `NoMetrics`, `ClusterError`, `SomePodsAreNotWorking`.
- **Backup daemon and DR** — definitions backup, switchover, standby.
- **Upgrades** — `rabbitmq-operator-rollout`, 3.13 → 4.x, feature
  flags, CMQ → quorum.
- **Log analysis** — `grep` of attached RabbitMQ pod, operator, and
  pre-upgrade Job logs against the documented error signatures
  ([references/log-analysis.md](./references/log-analysis.md)).

This skill applies to any Qubership RabbitMQ cluster managed by the
kopf-based `rabbitmq-operator` deployed from
`operator/charts/helm/rabbitmq`. The operator owns reconciliation;
manual changes to operator-owned objects are overwritten on the next
reconcile.

`troubleshooting.md` and `maintenance.md` are copies of `docs/public/*.md`
in this repository, synced by the `Sync Troubleshooting Skill` workflow. Do
**not** read either of them in full for a single symptom.

| Reference | Fact source for |
| --- | --- |
| [references/troubleshooting.md](./references/troubleshooting.md) | Alerts and known failure modes (primary). |
| [references/maintenance.md](./references/maintenance.md) | Password/user change, backup and restore, ports, pod restarts and liveness. |
| [references/components.md](./references/components.md) | Architecture, deployment parameters, secrets. |
| [references/log-analysis.md](./references/log-analysis.md) | Log search method and error signatures. |

Other guides are not bundled with the skill. When the repository is
available, read them by path with the same header-first method; when
it is not, rely on the facts already summarised in this file:

| Repository path | Fact source for |
| --- | --- |
| `docs/public/installation.md` | Deployment parameters, Deployer job errors, upgrade path, partition handling. |
| `docs/public/disasterRecovery.md` | DR modes, switchover, `/healthz`, `/sitemanager`. |
| `docs/public/monitoring.md` | Dashboards, metrics, and alert expressions. |
| `docs/public/security.md` | Ports, default user, secrets, security settings. |
| `docs/public/TLS.md` | TLS secrets and certificate renewal. |

## Component Overview

Read [references/components.md](./references/components.md) for the
operator architecture and the critical configuration paths: deployment
parameters, their defaults, and secrets.

### Forbidden actions

Never recommend these without explicit user approval and ticket
evidence:

- Reinstall or wipe data (`rabbitmq.clean_rabbitmq_pvs: true`, PVC
  delete, `rm` under `/var/lib/rabbitmq`) without stating that all
  messages, queues, users, and vhosts on that node are lost and getting
  confirmation. Prefer the narrow fix in the reference section first.
- Delete or restart pods of the **trusted** partition before the
  isolated nodes rejoin — follow `Network Partition Recovery` order.
- Delete the PVC of a pod with a healthy disk to "rejoin" it. A fresh
  PVC is only for `Disk Failure on One Node`.
- Delete `.erlang.cookie` while RabbitMQ runs under the wrong user: it
  is recreated at once with the same wrong permissions. Stop RabbitMQ
  on that node first.
- Change `rabbitmq.hostpath_configuration` or the storage class during
  an upgrade. Moving between storage modes needs a reinstall.
- Disable `statusProvisioner.enabled` for a Deployer job run; the job
  then fails.
- Upgrade a broken cluster. Make it healthy (or reinstall the same
  version) first, then upgrade.
- Skip a minor version or the intermediate image on the 3.13 → 4.x
  path, or upgrade to 4.x while `classic_queue_mirroring` is in use.
- Recommend live `kubectl edit` of operator-owned objects as a
  permanent fix — change the deployment parameter and run the upgrade.
- Set `RABBITMQ_VM_MEMORY_HIGH_WATERMARK`, `RABBITMQ_SSL_*`,
  `RABBITMQ_MANAGEMENT_SSL_*`, `RABBITMQ_DEFAULT_USER_FILE`, or
  `RABBITMQ_DEFAULT_PASS_FILE` through `rabbitmq.environmentVariables`.
  The entrypoint exits and every pod goes into CrashLoopBackOff.
- Give the watermark in any format other than two-digit `NN%`, or the
  memory limit as fractional `G`/`Gi`.
- Repeat in `customConfigProperties` a key that the chart already
  renders from a dedicated parameter (`vm_memory_high_watermark.*`,
  `total_memory_available_override_value`, `cluster_name`,
  `cluster_partition_handling`, `default_queue_type`,
  `cluster_formation.*`, TLS `ssl_options.*` / `listeners.*`). Change
  the dedicated parameter instead.
- Edit `rabbitmq.conf`, `advanced.config`, or `enabled_plugins` inside
  a pod. The files come from ConfigMap `rabbitmq-config` and are lost on
  restart.
- Run `rabbitmqctl stop_app` outside a documented procedure, or
  without `/tmp/BACKUP_FLAG_FILE` in the pod: liveness (`check_running`)
  restarts the pod, and a stopped app raises `SomePodsAreNotWorking`.
- Recommend `rabbitmqctl forget_cluster_node`, `reset`, `force_reset`,
  or `force_boot`. No reference procedure uses them; use
  `Network Partition Recovery`, `Cluster Formation`, or
  `Disk Failure on One Node`.
- Recommend classic mirroring (`ha-mode` policies) as an HA fix.
  Use quorum queues.
- Create or change policies, users, or vhosts on a DR `standby` site
  as a fix: the switchover to `active` restores the last backup from
  the other site and overwrites them.
- Recommend HiPE (`RABBITMQ_HIPE_COMPILE`, `hipe_compile`). The images
  run RabbitMQ 3.13 and 4.x, which have no HiPE support.

## Common Failure Modes

Use these after the matching reference section confirms the failure is
a sizing, configuration, or cluster-formation problem, not data
corruption.

### Memory alarm / OOMKilled

Symptom: `memory resource limit alarm set`, `MemoryAlarm`,
`connection.blocked` on clients, liveness restarts while the alarm is
active, or `OOMKilled` (exit code 137).

- Check `rabbitmq-diagnostics memory_breakdown` and
  `rabbitmq-diagnostics alarms` first. Large `connection_*` or
  `queue_procs` usage points to client behaviour (more than 500
  channels per connection, unconsumed backlog), not to the limit.
- Tune `rabbitmq.resources` (requests = limits, whole `Gi` or `Mi`)
  and `rabbitmq.custom_params.rabbitmq_vm_memory_high_watermark`. The
  watermark is a share of `total_memory_available_override_value`,
  which comes from `rabbitmq.resources.limits.memory`.
- Raising the watermark without raising the memory limit leads to
  `OOMKilled`. Keep it at or below `80%`; above it the broker can
  exceed the container limit and dashboards show wrong memory data
  ([maintenance.md](./references/maintenance.md)
  `Problems with Restarting RabbitMQ Pods and Liveness Probe`).

### Disk alarm / PVC full

Symptom: `disk resource limit alarm set`, `DiskAlarm`, publishers
blocked, `No space left on device`, or a pod that does not start after
a restart with a full PV.

- Free space (drain or purge queues) or grow the storage by the
  documented procedure. The chart does not resize existing PVCs
  `default-vct-name-rmqlocal-N`: `rabbitmq.resources.storage` only
  changes the volume claim template
  (`docs/public/installation.md` header starting
  with `Deployer Job Fails and Operator Contains "Forbidden`). Growing
  an existing PVC depends on `allowVolumeExpansion` of its storage
  class; keep `rabbitmq.resources.storage` equal to the new size.
- Do not lower the alarm threshold and do not delete PVCs.
  `rabbitmq.clean_rabbitmq_pvs` is forbidden without confirmation.
- The chart sets no `disk_free_limit`; RabbitMQ uses its 50 MB default,
  and the `DiskAlarm` Prometheus rule hard-codes the same 50 MB.
  `disk_free_limit.relative` is a multiple of broker memory, not a
  share of the disk: with the default 2Gi limit and 1024Mi PVC, `0.5`
  or higher puts the node in alarm almost at once.

### Network partition

Symptom: `rabbitmq-diagnostics cluster_status` lists partitions, nodes
run standalone, or pods on the minority side are NotReady.

- The default behaviour comes from `rabbitmq.cluster_partition_handling`.
  Empty means `autoheal` below 3 replicas and `pause_minority` from 3.
  Keep the default unless the ticket shows the mode itself is wrong.
- Recover with `Network Partition Recovery`; do not invent a
  `rabbitmqctl` sequence.

### Cluster does not form / pods NotReady on first start

Symptom: persistent pods never formed one cluster on first install, or
new pods stay NotReady waiting for a quorum.

- Check RBAC and DNS: `Failed to get nodes from k8s`, `nxdomain`, or a
  `rabbit_mnesia:init_from_config` crash point to
  `RabbitMQ Does Not Have Enough Permissions to Form a Cluster`.
- Check whether `/var/lib/rabbitmq/started_at_least_once` exists.
  Formation runs only before it is written.
- Until the first successful start, preStop deletes
  `/var/lib/rabbitmq/*`, so restarting such a pod discards its data.
  Then follow `Cluster Formation`.

## Reading the reference files

1. Grep headers with line numbers first, for example:
   `grep -n '^#' references/troubleshooting.md`
2. Match the symptom against the jump tables below (or the raw headers
   if the tables are stale).
3. Read from the matched header through the **next header of the same
   or higher level**. A `##` section includes its `###` children; stop
   at the next `##` or `#`. Never load the whole file for one lookup.

## Symptom → reference section

Tickets rarely name the Prometheus alert. Match on what the reporter
actually sees — pod status, `kubectl describe` events, log lines,
client errors — not only on alert names.

| Symptom | Header in [references/troubleshooting.md](./references/troubleshooting.md) |
| --- | --- |
| Alert `NoMetrics`; no `rabbitmq_identity_info` series; empty RabbitMQ dashboards | NoMetrics |
| Alert `ClusterError`; more than one `rabbitmq_cluster` in the namespace | ClusterError |
| Alert `SomePodsAreNotWorking`; app stopped by `rabbitmqctl stop_app`; pod Running but node absent from `cluster_status` | SomePodsAreNotWorking |
| Alert `MemoryAlarm`; memory near `vm_memory_high_watermark`; `rabbitmq-diagnostics alarms` lists a memory alarm | MemoryAlarm, then Memory Limit Alarm |
| Pod `OOMKilled` (`Last State: Terminated, Reason: OOMKilled`, exit code 137); restarts under load | MemoryAlarm, then [maintenance.md](./references/maintenance.md) `Problems with Restarting RabbitMQ Pods and Liveness Probe` |
| Pod in `CrashLoopBackOff` or restarting on liveness failure with a memory or disk alarm active | MemoryAlarm / DiskAlarm, then Memory Limit Alarm / Disk Limit Alarm |
| Alert `DiskAlarm` (free disk below 50 MB); PV almost full; `No space left on device` | DiskAlarm, then Disk Limit Alarm |
| Clients report `connection.blocked`, publishers hang or time out, consumers still work | Memory Limit Alarm / Disk Limit Alarm |
| Pod stuck NotReady after restart while `check_virtual_hosts` fails | Vhost is Down due to a Corrupted Recovery File |
| Before any action: is the monitoring pod up? | Dispositions |
| Persistent pods never formed one cluster on first install | Cluster Formation |
| `cluster_status` shows partitions; pause_minority / autoheal | Network Partition Recovery |
| `Failed to get nodes from k8s`, `nxdomain`, `rabbit_mnesia:init_from_config` crash | RabbitMQ Does Not Have Enough Permissions to Form a Cluster |
| Boot fails with `rabbit_queue_index,parse_segment_entries` | Queue Index Corruption |
| `rabbit_variable_queue` `function_clause`, `Restarting crashed queue` | Queue Message Corruption |
| `vhost '…' is down`, `not_a_dets_file … recovery.dets` | Vhost is Down due to a Corrupted Recovery File |
| Pod lost or redeployed; `rabbit_connection_tracking` `no_exists` errors | RabbitMQ Pod Outage |
| `rabbit_disk_monitor` terminating, `unparseable` | RabbitMQ Process Failure |
| `memory resource limit alarm set`, publishers blocked | Memory Limit Alarm |
| `disk resource limit alarm set`, publishers blocked | Disk Limit Alarm |
| One node behaves as out of disk or its vhosts stop after restart | Disk Failure on One Node |
| `.erlang.cookie contents do not match`, `must be accessible by owner only` | Problems with .erlang.cookie |
| `BOOT FAILED` with `error:{badmatch,{error,einval}}` on NFS | badmatch,{error,einval} error on NFS Storage |
| Operator log: `object is being deleted: StatefulSet.apps "rmqlocal" already exists` (409) | Operator Contains "Object is being deleted: statefulsets.apps already exists..." Error |
| Helm upgrade stopped by Job `rabbitmq-operator-rollout` | Pre-upgrade Job Failed |

### Other reference files

| Symptom | Reference and header |
| --- | --- |
| Deployer job fails: status check, unknown CRD fields, template errors, `Forbidden: updates to statefulset spec` | `docs/public/installation.md` headers starting with `Deployer Job` |
| Upgrade path, feature flags, intermediate 4.2 image | `docs/public/installation.md` header `Version Upgrade and Feature Flags` |
| Classic mirrored queues blocking 4.x | `docs/public/installation.md` header `Migration From CMQ to Quorum queues` |
| Default partition handling per replica count | `docs/public/installation.md` header `Partition handling` |
| Pod restart loops, liveness failures, more than 500 channels per connection | [maintenance.md](./references/maintenance.md) header `Problems with Restarting RabbitMQ Pods and Liveness Probe` |
| Password or user change | [maintenance.md](./references/maintenance.md) headers `Change RabbitMQ Default Password`, `Change RabbitMQ Username and Password` |
| Definitions backup and restore, manual message (Mnesia) backup | [maintenance.md](./references/maintenance.md) header `Backup and Recovery` |
| DR switchover, `/healthz`, `/sitemanager` | `docs/public/disasterRecovery.md` |
| Dashboards and alert expressions | `docs/public/monitoring.md` |
| Ports, default user, TLS secrets, certificate renewal | `docs/public/security.md`, `docs/public/TLS.md` |

Start from the exact error text, the pod name (`rmqlocal-N` or
`rmqlocal-N-0`), and whether the failure is in a RabbitMQ pod, in the
operator, or in a Helm hook Job. Check attachments for logs and custom
resources before asking for them.

## Clustering and partitions

- `rabbitmq-diagnostics cluster_status` from any reachable pod shows
  running nodes and partitions. `rabbitmq-diagnostics check_cluster`
  confirms recovery.
- `pause_minority` (3+ replicas) stops RabbitMQ on the minority side;
  those pods go NotReady while the majority keeps serving. `autoheal`
  (1–2 replicas) restarts the losing side and can drop in-flight
  messages.
- `ClusterError` with a healthy cluster usually means a second
  RabbitMQ in the same namespace: count distinct `rabbitmq_cluster`
  values before touching pods.
- Non-mirrored classic queue messages on a pod **without** a PVC are
  lost when that pod is lost. Event logging queues are quorum queues.

## DR

`standby` is not a crash. In standby only the backup daemon is scaled
down; RabbitMQ pods keep running, and DR replicates **definitions**
only (vhosts, users, queues, exchanges), never messages.

- Check the role: `GET http://rabbitmq-disaster-recovery.<NS>:8080/sitemanager`
  (`mode`, `status`) or CR `status.disasterRecoveryStatus`.
- Health: `GET /healthz` returns `up`, `degraded`, `down`, or
  `disable`.
- Failed switchover: retry in the order active → standby, then
  standby → active (`docs/public/disasterRecovery.md`
  header `Troubleshooting`).

Do not recommend restoring definitions or rebuilding the cluster
solely because the site is in standby.

## Deploy channel

The chart is installed and upgraded by the **Deployer job** (or
`helm upgrade` with the same parameters file). Parameter names match
chart values. Phrase changes as described in `Recommendation
discipline` below.

Failed install or upgrade — check in this order:

1. Hook Job `rabbitmq-operator-rollout` (`pre-upgrade`,
   `hook-delete-policy: before-hook-creation,hook-succeeded` — gone on
   success, left on failure). It reads running versions, rejects
   unsupported version jumps, and scales the operator to 0 for a version
   step. See `Pre-upgrade Job Failed` in the reference.
2. Operator logs: `kubectl logs deployment/rabbitmq-operator`. kopf
   `PermanentError` is **not retried**; fix the cause and rerun the
   upgrade:
   - `please create RabbitMQ secret.` — `rabbitmq-default-secret` is
     missing.
   - `RabbitMQ pods are not ready` / `RabbitMQ cluster fails to come
     up.` — pods or `/api/nodes` did not reach the replica count in
     time; go to the RabbitMQ pod logs.
   - `Changing storage configuration is not allowed.` — storage mode
     changed on upgrade; reinstall is required.
3. CR status: `kubectl get rabbitmqservices rabbitmq-service -o yaml`.
4. CRD or Helm release problems: unknown fields after an upgrade →
   `docs/public/installation.md` `CRD Upgrade` and
   `Automatic CRD Upgrade`; Kubernetes upgraded before the application
   → `What to Do if a Kubernetes Version is Upgraded Before Application?`.

## Log Analysis Tips

Before searching logs, read
[references/log-analysis.md](./references/log-analysis.md): first checks,
the `grep` method, error signatures, and checks for upgrade, backup, and
DR.

## Safety

Commands in the references are recommendations for an authorized
operator, not permission to run them. Before deleting pods, PVCs, data
under `/var/lib/rabbitmq`, secrets, or certificates, changing
credentials, or setting `clean_rabbitmq_pvs`, get explicit user
approval and confirm the namespace, active/standby side, affected
data, and recovery path.

## Assessment

Report the matched reference header, the evidence that selected it,
the impact, and only the resolution steps that section supports. State
what the evidence could not answer. Do not invent a root cause.

### Recommendation discipline

- Phrase every change as: "Set deployment parameter `<key>`: `<value>`
  in the rabbitmq chart values and run the upgrade through the normal
  delivery channel (Deployer job or `helm upgrade`)."
- OnDelete: without `rabbitmq.auto_reboot: true` the change reaches
  pods only after they restart — restart the `rmqlocal` pods one at a
  time ([maintenance.md](./references/maintenance.md)
  `Change the Number of Running Pods or Configuration`).
- Do not recommend `kubectl edit` of operator-owned objects (StatefulSet
  `rmqlocal`, its pods, ConfigMap `rabbitmq-config`) as a permanent
  fix. The operator owns the StatefulSet and pods; Helm renders the
  ConfigMap. Both overwrite manual changes on the next reconcile or
  upgrade.
- Do not recommend wiping data or deleting PVCs as a fix for a
  configuration problem.
- Recommend only parameters listed in `Critical configuration paths`
  ([references/components.md](./references/components.md)),
  or ones confirmed with `grep -n '<parameter>'` in
  `docs/public/installation.md` or
  `operator/charts/helm/rabbitmq/values.yaml` when the repository is
  available. Use a dedicated parameter when one exists.
- Use `customConfigProperties` only for a `rabbitmq.conf` key that is
  valid for the running RabbitMQ version (3.13 or 4.x). When you cannot
  confirm the key, omit the recommendation — do not fall back to
  `rabbitmqctl set_parameter`, env variables, or in-pod file edits.
- When a list parameter is changed, give the full resulting list.
  Helm replaces lists, so defaults such as
  `deprecated_features.permit.transient_nonexcl_queues = true` must be
  kept.
- Name the data impact and restart impact of every recommendation.

## When to Escalate

Escalate when:

- the queue index, message store, or a vhost is corrupted and there is
  no definitions or messages backup;
- the cluster does not form while DNS and RBAC work;
- a kopf `PermanentError` repeats after its stated cause is fixed;
- a partition does not recover with `Network Partition Recovery`;
- a DR switchover still fails after a retry in the order
  active → standby, standby → active;
- the 3.13 → 4.x upgrade or feature flags fail after the documented
  steps;
- the operator crashes or loops on reconcile.

Attach:

- logs of the operator and of the affected `rmqlocal` pods;
- `kubectl get rabbitmqservices -n <ns> -o yaml` and
  `kubectl get pods,pvc -n <ns> -o wide`;
- output of `rabbitmq-diagnostics cluster_status` and
  `rabbitmq-diagnostics alarms`;
- logs of Job `rabbitmq-operator-rollout` (for upgrades);
- `/healthz` and `/sitemanager` from both sites (for DR).
