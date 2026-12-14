## Context

See proposal.md — Why for the motivation.

Two storage topologies exist, and they behave very differently:

```
NON-HOSTPATH (StorageClass) -- the supported, modern path
  StatefulSet "rmqlocal"  replicas = N
    volumeClaimTemplates: [ "default-vct-name" ]        handler.py:104, :774
       +--> PVCs: default-vct-name-rmqlocal-0 .. -{N-1}
  pods: rmqlocal-0 .. rmqlocal-{N-1}

HOSTPATH (installation.md:898 calls it obsolete)
  StatefulSets "rmqlocal-0" .. "rmqlocal-{N-1}", each replicas = 1
    no volumeClaimTemplates; standalone PVCs pinned via volumeName to a PV
       +--> PVCs: {pv}-rmq-pvc  or  rabbitmq-{i}-rmq-pvc     handler.py:632
  pods: rmqlocal-{i}-0
```

Relevant existing machinery:

- `_update_already_presented_rmq_statefulset` (`handler.py:612-630`) already absorbs the immutable-`volumeClaimTemplates` rejection by orphan-deleting and recreating the StatefulSet. The hardest obstacle to this feature is therefore already solved; what is missing is patching the existing PVCs and cycling the pods.
- `list_rmq_pvcs` (`:444`) selects PVCs by `app=rmqlocal`; the operator sets that label explicitly in `apply_pvc` (`:643`). `get_expected_rmq_pvc_names` (`:456`) already branches on `is_hostpath()` and yields the correct PVC names for both topologies.
- `_ensure_pvc_annotations` (`:484-503`) shows the established read-mutate-replace pattern for PVCs.
- Failures reach the deploy job through `update_status(FAILED, "Error", message)` (`:1960`) followed by `raise kopf.PermanentError(message)`. The status provisioner job watches the `RabbitMQService` CR (`status-provisioner-job.yaml:57`) and reports the condition. This pair is already used for eight other failure modes.
- `templates/role.yaml:24-40` already grants `create/get/list/patch/update/watch/delete` on `pods` and `persistentvolumeclaims`.

The reference implementation is `Netcracker/qubership-opensearch` PR #573 (`operator/controllers/opensearch_reconciler.go`), which performs the equivalent resize in the operator's reconcile loop using a pod finalizer and a 10-minute hold timeout.

## Goals / Non-Goals

**Goals:**
- Keep all resize logic in one place, in the operator that already owns the StatefulSet and the PVCs.
- Make a rejected resize a true no-op on the cluster: no volume, no pod, no data touched.
- Make the externally observable behaviour identical on every StorageClass, so the scenarios in the spec are testable anywhere.

**Non-Goals:**
- Pre-flight validation in the Helm pre-upgrade hook (see Decision 1).
- Reading StorageClass capabilities (see Decision 6).
- Any new Helm parameter or CRD field to enable or tune the feature — it is driven entirely by the existing `rabbitmq.resources.storage`.

## Decisions

### 1. Operator reconcile, not the pre-deploy job

**Chosen:** All logic — gate and resize — lives in the operator's create/update reconcile. The `rabbitmq-operator-rollout` pre-upgrade job is not touched.

In this product "job" means the deployer job, which fails when the `RabbitMQService` CR reports a `Failed` condition. The operator can therefore satisfy every "job fails with ..." requirement without a Helm hook being involved at all.

**Alternative considered:** an additional pre-check in `templates/pre-deploy/job.yaml`, which would fail before Helm applies the new CR. Rejected:

| | Pre-deploy job gate | Operator gate |
|---|---|---|
| Covers RabbitMQ 3.x | No — `job.yaml:1` is gated `major >= 4` | Yes |
| Covers direct CR edits (no Helm) | No | Yes |
| RBAC | needs new `persistentvolumeclaims` rules | already granted |
| Desired size available | needs a new env var | already in `self._res['storage']` |
| Logic lives in | two places | one place |

A second gate would duplicate validation that the operator must perform anyway, and would silently not protect 3.x clusters. One gate, in the operator, is both broader and smaller.

**Accepted consequence:** on a rejected resize, Helm has already applied the new CR, so `spec.rabbitmq.resources.storage` holds the rejected value while the PVCs keep the old one. This matches how every other operator failure already behaves (`RabbitMQ tests failed`, `backup daemon is not ready`) and satisfies the spec, which requires volumes, data and pods to be unchanged — not the CR.

### 2. Gate first, before anything mutates

**Chosen:** The gate (hostpath check, shrink check, no-change check) runs at the top of the create/update reconcile, before `update_config()` at `handler.py:2252`.

The spec requires that a rejected shrink leaves volumes and data unchanged, and that a StorageClass without expansion support leaves volumes unchanged and pods Running. Placing the gate before any mutation delivers both by construction: the rejection path performs no writes whatsoever.

**Alternative considered:** validating inside the resize step, after `update_config()` and `reconcile_pvc_annotations()`. Rejected — by then PVC annotations and the ConfigMap have already been written, so "nothing changed" is no longer true.

### 3. Resize the PVCs before updating the StatefulSet

**Chosen:** PVC patching and pod cycling complete before `update_stateful_set("rmqlocal")` (`:1410`) runs.

If the StatefulSet were updated first it would hit the immutable-template rejection and orphan-delete/recreate itself (`:627`) before any resize failure is discovered — again breaking the "unchanged" guarantee. Resizing first also means that by the time `update_stateful_set` runs, the template and the PVCs already agree.

There is a second reason: the orphan-delete window leaves the pods briefly unmanaged. Deleting a pod during that window would leave nothing to recreate it. Keeping the two operations strictly sequential avoids the interaction entirely.

### 4. Always cycle the pods; do not detect online vs offline expansion

**Chosen:** After patching the PVCs, every broker is cycled, one at a time, regardless of whether the StorageClass expanded the filesystem online.

The reference implementation polls for a `Resizing` / `FileSystemResizePending` condition and skips the restart when expansion completed online. That is strictly less code to *not* do, and avoids a worse problem: with conditional restarts, whether brokers restart depends on the cluster's CSI driver, so the "restarted one at a time" scenario is unobservable on a driver that expands online and cannot be covered by a Robot test that passes everywhere.

| | Conditional restart | Always restart |
|---|---|---|
| Code paths | two | one |
| Disruption on online-expansion StorageClasses | none | one rolling restart |
| Spec scenario testable on any cluster | no | yes |

Always-restart trades an avoidable rolling restart on some StorageClasses for deterministic, testable behaviour and less code. A storage increase is a deliberate, infrequent operation, and the restart is one broker at a time with quorum maintained.

### 5. A pod finalizer, not a scale-down, to hold the volume unmounted

**Chosen:** To cycle a broker, add finalizer `netcracker.com/pvc-resize` to the pod, delete the pod, wait for its containers to stop, wait for the volume to reach the requested capacity, then remove the finalizer so the StatefulSet recreates the pod.

The finalizer is load-bearing, not incidental. Offline filesystem expansion can only complete while the volume is unmounted, but the StatefulSet recreates a deleted pod within seconds and remounts the volume first. Holding the pod in `Terminating` with its containers stopped keeps the volume unmounted for exactly the window the resize controller needs.

**Alternative considered:** scaling the StatefulSet replicas to 0 and back. Rejected for the non-hostpath topology, where a single StatefulSet holds all N replicas — scaling it to 0 takes the whole cluster down and loses quorum, directly contradicting the availability requirement. Per-broker scaling is only expressible in the hostpath topology, which this change does not support.

Crash recovery relies on finalizer presence alone: a pod found already carrying the finalizer at the start of a reconcile was held by a previous, interrupted run, and is released once its volume has reached the requested size. No additional state field is introduced.

### 6. Do not pre-check `allowVolumeExpansion`

**Chosen:** Patch the claim and let the API server reject it when the StorageClass does not permit expansion; surface that error.

Reading StorageClasses requires a ClusterRole, because they are cluster-scoped, while the operator currently holds only a namespaced Role. The API server's rejection is authoritative, already carries an accurate message, and arrives before any pod is touched — so the extra permission would buy nothing. This matches the reference implementation, which also never reads the StorageClass.

### 7. Descending ordinal order

**Chosen:** Cycle brokers from ordinal `N-1` down to `0`.

This matches both the StatefulSet controller's own rolling-update direction and the reference implementation, so the disruption order is the one operators already expect from any other RabbitMQ rollout.

### 8. Local persistent volumes are rejected, not silently skipped

**Chosen:** A changed storage size with `hostpath_configuration: true` fails the deploy immediately.

hostPath PVs have no expansion controller, so a patched claim would stay pending until the 10-minute budget expired and then report a misleading timeout. Failing immediately with an accurate message is strictly better. A silent no-op was rejected because that is precisely the current broken behaviour this change exists to remove.

## Risks / Trade-offs

| Risk | Mitigation |
|------|-----------|
| `statusProvisioner.podReadinessTimeout` is `300` (values.yaml:448), shorter than the 10-minute per-volume budget. A long resize could fail the deploy with a provisioner readiness timeout instead of the intended message, or instead of succeeding. Always-restart makes this more likely, since every resize now cycles N pods. | Verify against a real cluster how that timeout is scoped (it belongs to an external image). If it does bite, raise the default alongside this change — a backward-compatible values change. Tracked as a task. |
| Always-restart imposes a rolling restart on StorageClasses that expand online, where none is technically required. | Accepted deliberately (Decision 4). One broker at a time, quorum maintained, and only when the size actually changes. |
| Operator killed while a pod is held by the finalizer leaves that pod stuck in `Terminating`. | The next reconcile detects the finalizer, waits for the volume to reach the requested size, and removes it. Finalizer removal is also retried on conflict. |
| Patching PVCs succeeds but a later broker fails to return, leaving the cluster with a mix of resized and unresized volumes. | Volumes are only ever grown, never shrunk, so a partial run is safe and the next deploy resumes from where it stopped. The deploy fails loudly rather than reporting success. |
| A resize triggers a rolling restart that a user did not expect from an apparently routine value change. | Documented in `installation.md` as part of this change. |

## Migration Plan

1. Upgrade with an unchanged `rabbitmq.resources.storage` — the gate's no-change branch returns immediately and the deploy behaves exactly as it does today. No restarts, no volume changes.
2. To grow storage, confirm the StorageClass has `allowVolumeExpansion: true`, then upgrade with the larger value. The operator patches the claims and cycles brokers one at a time.
3. Clusters already showing the divergence described in proposal.md — StatefulSet template larger than the actual PVCs — are repaired by the first deploy after this change, because the gate compares against the live PVC size rather than the template.
4. **Rollback:** revert the operator image. Volumes already grown stay grown, which is safe; the only loss is the ability to grow them further. Reverting `rabbitmq.resources.storage` to its smaller original value is *not* a rollback path — it will be rejected as a shrink. Leave the value at the grown size.

## Open Questions

- How `statusProvisioner.podReadinessTimeout` is scoped by the status provisioner image, and therefore whether its default must be raised. Answerable by a cluster test during implementation; the fallback is a values default bump that changes neither the specs, the approach, nor the task breakdown.
