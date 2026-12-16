# Log Analysis Tips

### First checks

1. Monitoring is alive (`Dispositions`): if `NoMetrics` fires too, fix
   metrics first — other alerts are blind.
2. `kubectl get pods -l app=rmqlocal` and
   `rabbitmq-diagnostics cluster_status` — pod count, readiness, and
   partitions.
3. RabbitMQ pod logs for the exact error line, then operator logs
   (`deployment/rabbitmq-operator`) for reconcile errors.
4. Free disk and memory against the alarm thresholds, and whether the
   PV is NFS or hostpath.
5. Then jump to the matching reference section.

### Searching provided logs

Logs attached to a ticket are the primary evidence. Search them with
`grep` before you read them: do not load a whole log, and do not ask
for logs that are already attached.

1. **Classify each file by source.** The source decides which
   signatures apply:

   ```sh
   grep -lF 'kopf.objects' <files>        # operator (deployment/rabbitmq-operator)
   grep -lF 'rabbit@rmqlocal' <files>     # RabbitMQ pods (rmqlocal-N, rmqlocal-N-0)
   grep -lE '^running .*, target ' <files> # pre-upgrade Job rabbitmq-operator-rollout
   ```

   Use `zgrep` with the same options for `.gz` files. Unpack an
   archive into its own new, empty directory before you search it.

2. **Run the signature sweep** over all files. It uses fixed strings
   (`-F`), because the signatures contain `{ } ( ) [ ] .`, and keeps
   their exact case. Do not add `-i` to `-F`: some GNU grep builds
   (for example, grep 3.0 in Git for Windows) abort on that combination.

   ```sh
   grep -nHF \
     -e 'resource limit alarm set' -e 'Publishers will be blocked' \
     -e 'vm_memory_high_watermark' -e 'No space left on device' \
     -e 'Failed to get nodes from k8s' -e 'nxdomain' -e 'init_from_config' \
     -e 'timeout_waiting_for_tables' \
     -e 'parse_segment_entries' -e 'could_not_start,rabbit' \
     -e 'rabbit_variable_queue' -e 'Restarting crashed queue' -e 'failed to initialise' \
     -e 'not_a_dets_file' -e 'recovery.dets' -e 'access to vhost' \
     -e 'rabbit_connection_tracking' -e 'tracked_connection_on_node' \
     -e 'rabbit_disk_monitor' -e 'unparseable' \
     -e '.erlang.cookie' -e 'BOOT FAILED' -e 'badmatch,{error,einval}' \
     -e 'object is being deleted' -e 'Forbidden: updates to statefulset spec' \
     -e 'PermanentError' -e 'failed with an exception' \
     -e 'please create RabbitMQ secret' -e 'RabbitMQ pods are not ready' \
     -e 'RabbitMQ cluster fails to come up' -e 'Changing storage configuration is not allowed' \
     -e 'RabbitMQ upgrade failed' -e 'Failed to enable RabbitMQ feature flags' \
     -e 'Environment variable "' -e 'Switchover failed' \
     -e 'requires RabbitMQ 3.13 or newer' -e 'classic mirrored queues are still in use' \
     -e 'downgrade is not supported' -e 'missing image' -e 'target version is absent' \
     -e 'version file is unreadable' -e 'running version could not be determined' \
     -e 'deprecated-features/used' \
     -e 'restoring operator replicas' -e 'failed to restore operator' \
     -e 'OOMKilled' -e 'Liveness probe failed' -e 'Readiness probe failed' \
     <files> | cut -c1-300 | head -200
   ```

   For a large log, count first and look at the distinct hits:
   `grep -ohF -e '<sig1>' -e '<sig2>' <file> | sort | uniq -c | sort -rn`.

3. **Map every hit** with the signature table below to a reference
   header, then read that section as described in `Reading the
   reference files`.

4. **Read the multi-line context.** Erlang crash reports and kopf
   tracebacks span many lines, and the cause is inside the block, not in
   the first line:

   ```sh
   grep -nF -A12 'Reason for termination' <file>   # Erlang generic server crash
   grep -nF -A20 'BOOT FAILED' <file>              # boot error description
   grep -nF -A40 'failed with an exception' <file> | grep -E 'ApiException|Reason:|"message"|PermanentError'
   ```

5. **Find the first failure.** Take the earliest matching line for each
   node. Later `CRASH REPORT`, `Restarting crashed queue`, and kopf
   `Will retry.` lines are usually consequences. Note the node
   (`rabbit@rmqlocal-N…`), vhost, queue, and file path from the line.

6. **If no signature matches,** search generically, then map the
   process or module name to a header:

   ```sh
   grep -nE -i '\[(error|critical)\]|ERROR|CRASH REPORT|terminating|partition' <file> | head -100
   ```

   Say in the assessment that no documented signature matched.

7. **Quote the evidence.** In the assessment, give the file name, line
   number, and the exact line for every signature you used.

For a live cluster, read the same sources directly. For a pod in
CrashLoopBackOff or after a liveness restart, read the **previous**
container:

```sh
kubectl logs -n <ns> <rmqlocal-pod> --previous
kubectl describe pod -n <ns> <rmqlocal-pod>     # OOMKilled, exit code 137, probe failures
kubectl logs -n <ns> deployment/rabbitmq-operator
kubectl logs -n <ns> job/rabbitmq-operator-rollout
kubectl get rabbitmqservices rabbitmq-service -n <ns> -o yaml
```

### Error signatures

Unmarked strings are quoted in the guides. Strings marked † are
exact messages from the operator code (`operator/src`) that the guides
do not quote: the message names its cause, and the header column gives
the closest section.

RabbitMQ pods (`rmqlocal-N`, `rmqlocal-N-0`):

| Fixed string in the log | Header (`troubleshooting.md` unless named) |
| --- | --- |
| `memory resource limit alarm set` | Memory Limit Alarm, MemoryAlarm |
| `vm_memory_high_watermark clear` | Memory Limit Alarm (the alarm has cleared) |
| `disk resource limit alarm set` | Disk Limit Alarm, DiskAlarm |
| `Publishers will be blocked until this alarm clears` | The alarm line just above it: Memory Limit Alarm or Disk Limit Alarm |
| `No space left on device` | DiskAlarm, Disk Limit Alarm |
| `Failed to get nodes from k8s`, `nxdomain`, `rabbit_mnesia:init_from_config` | RabbitMQ Does Not Have Enough Permissions to Form a Cluster |
| `timeout_waiting_for_tables` | Network Partition Recovery (step 6) |
| `rabbit_queue_index,parse_segment_entries` (inside `could_not_start,rabbit`) | Queue Index Corruption |
| `rabbit_variable_queue`, `Restarting crashed queue`, `failed to initialise` | Queue Message Corruption |
| `not_a_dets_file` with `recovery.dets` | Vhost is Down due to a Corrupted Recovery File |
| Client side: `access to vhost '…' refused` / `vhost '…' is down` | Vhost is Down due to a Corrupted Recovery File |
| `Generic server rabbit_connection_tracking terminating`, `no_exists`, `tracked_connection_on_node` | RabbitMQ Pod Outage |
| `Generic server rabbit_disk_monitor terminating`, `unparseable` | RabbitMQ Process Failure |
| `.erlang.cookie contents do not match`, `changing permissions of '/var/lib/rabbitmq/.erlang.cookie'`, `must be accessible by owner only` | Problems with .erlang.cookie |
| `BOOT FAILED` with `error:{badmatch,{error,einval}}` | badmatch,{error,einval} error on NFS Storage |
| `BOOT FAILED` with another error | Read the `Error description:` block and map its module; an unknown `rabbitmq.conf` key also fails the boot (see `Template traps`) |
| Events: `OOMKilled`, exit code 137 | MemoryAlarm, then [maintenance.md](./maintenance.md) `Problems with Restarting RabbitMQ Pods and Liveness Probe` |
| Events: `Liveness probe failed` / `Readiness probe failed` | Liveness runs `check_running` and `check_local_alarms`, so search the pod log for an alarm. Readiness also runs `check_virtual_hosts`, so search for a down vhost. |

Operator (`deployment/rabbitmq-operator`, kopf):

| Fixed string in the log | Header or meaning |
| --- | --- |
| `object is being deleted: StatefulSet.apps "rmqlocal" already exists` (409) | Operator Contains "Object is being deleted: statefulsets.apps already exists..." Error |
| `Forbidden: updates to statefulset spec for fields` (422) | `docs/public/installation.md` `Deployer Job Fails and Operator Contains "Forbidden: updates to statefulset spec for fields..." Error` |
| `Handler 'on_create'` / `Handler 'on_update'` … `failed with an exception. Will retry.` | Retried. Read the traceback's `ApiException` and `"message"` lines. |
| † `PermanentError` | Not retried. Use the message on the same line (below), fix the cause, and rerun the upgrade. |
| † `please create RabbitMQ secret.` | `rabbitmq-default-secret` is missing (`Deploy channel`) |
| † `RabbitMQ pods are not ready` / `RabbitMQ cluster fails to come up.` | Pods did not reach the replica count; continue with the RabbitMQ pod logs |
| † `RabbitMQ pods are not ready, skip changing credentials` | The password change was skipped; see `Secrets` and [maintenance.md](./maintenance.md) `Change RabbitMQ Default Password` |
| † `Changing storage configuration is not allowed.` | Storage mode changed on upgrade; reinstall is required |
| † `Failed to enable RabbitMQ feature flags in pod` | `docs/public/installation.md` `Version Upgrade and Feature Flags` |
| † `RabbitMQ upgrade failed.` (CR status `failed to enable all feature flags`) | `docs/public/installation.md` `Version Upgrade and Feature Flags` |
| `timeout_waiting_for_tables` | Network Partition Recovery (step 6) |
| † `Environment variable "…" is incorrect` | An `rabbitmq.environmentVariables` entry does not contain exactly one `=` and was dropped |
| † `Switchover failed` | `docs/public/disasterRecovery.md` `Troubleshooting` |

Pre-upgrade Job (`job/rabbitmq-operator-rollout`). Its decision and
error lines start with `running <version>, target <version>`. Start
from `Pre-upgrade Job Failed` for all of them:

| Fixed string in the log | Next header |
| --- | --- |
| † `upgrade to 4.x requires RabbitMQ 3.13 or newer` | `docs/public/installation.md` `Version Upgrade and Feature Flags` |
| † `classic mirrored queues are still in use` | `docs/public/installation.md` `Migration From CMQ to Quorum queues` |
| † `missing image <major.minor>` | The intermediate or target image is not in the CR; check `rabbitmq.intermediateImages` and `Version Upgrade and Feature Flags` |
| † `downgrade is not supported` | The target is older than the running version |
| † `target version is absent`, `version file is unreadable`, `running version could not be determined` | The target or running version could not be read |
| † `deprecated-features/used returned` / `failed` | The management API is unreachable from the Job |
| † `restoring operator replicas`, `failed to restore operator` | The hook failed after scaling the operator to 0; check `deployment/rabbitmq-operator` replicas |

Read-only diagnostics, run with
`kubectl exec -n <ns> <rmqlocal-pod> -- rabbitmq-diagnostics <command>`:
`cluster_status`, `alarms`, `check_running`, `check_local_alarms`,
`check_virtual_hosts`, `check_cluster`.

### Upgrade

```sh
kubectl logs -n <ns> job/rabbitmq-operator-rollout
kubectl describe job rabbitmq-operator-rollout -n <ns>
```

The Job is deleted on success; if it is absent, the pre-upgrade step
passed.

### Backup and DR

- Logs of `deployment/rabbitmq-backup-daemon`; its state is
  `GET /health` on port 8080 ([maintenance.md](./maintenance.md)
  header `Backup Daemon Health`).
- DR endpoints on Service `rabbitmq-disaster-recovery` (served by
  `rabbitmq-operator`): `GET /healthz` and `GET /sitemanager` on both
  sites.
