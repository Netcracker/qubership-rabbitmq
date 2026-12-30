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

The reference implementation polls for a `Resizing` / `FileSystemResizePending` condition and skips the restart when expansion completed online. Rejected, because a conditional skip reintroduces the failure mode this change exists to remove.

The bug described in proposal.md is *silent divergence*: the claim reports the new size, the filesystem keeps the old one, and the deploy reports success. A conditional skip is only ever as trustworthy as the CSI driver's condition reporting. When a driver sets `FileSystemResizePending` late, reports it ambiguously, or never sets it, the skip fires, `status.capacity` never converges, and the deploy succeeds over a volume that was never grown - the original bug, rebuilt on a different trigger. Always cycling makes node-side expansion unconditional, so convergence is *enforced* by the post-restart capacity wait rather than *inferred* from a condition that may not arrive. The operator ships across OpenShift, EKS, AKS and bare-metal Ceph; per-driver reporting fidelity is not something it can assume.

| | Conditional restart | Always restart |
|---|---|---|
| Capacity convergence | inferred from a driver condition | enforced by an explicit wait |
| Divergence risk when the driver misreports | silent success on an ungrown volume | none |
| Disruption on online-expansion StorageClasses | none | one rolling restart |
| Resume states to disambiguate | three | two |

Three further points support it. Determinism: `installation.md` documents that an increase triggers a one-at-a-time broker restart, and that statement is only true on every cluster under always-restart. Precedent: `reboot_pods` (`handler.py:1421-1438`) already cycles every broker one at a time with a cluster-health check between each whenever `auto_reboot` is set, so this is the operator's established answer to a configuration change, not a new imposition. Resume: crash recovery keys on finalizer presence plus a capacity lag alone (see the end of Decision 5); a conditional skip would add a third state - *skipped because expansion finished online* versus *skipped because the operator died* - on the hardest path to verify.

The cost is accepted deliberately and is bounded: one rolling restart, one broker at a time, quorum maintained, only when the size actually changes. Note that the two `check_cluster_state` calls per broker sleep 30s before their first probe, so a grow pays that latency per broker even when every volume expands online instantly. A storage increase is a deliberate, infrequent operation; a silently ungrown volume is discovered months later when the disk fills.

### 5. A pod finalizer, not a scale-down, to hold the volume unmounted

**Chosen:** To cycle a broker, add finalizer `netcracker.com/pvc-resize` to the pod, delete the pod, wait for its containers to stop, wait for the controller-side expansion to finish, then remove the finalizer so the StatefulSet recreates the pod, and finally wait for the PVC to report the requested capacity.

The wait is split in two because PVC `status.capacity` is not a usable signal while the pod is held. On CSI drivers that need node-side expansion (most block drivers), the resizer grows the backing volume, sets the `FileSystemResizePending` condition on the claim and leaves `status.capacity` unchanged; kubelet updates `status.capacity` only after it has grown the filesystem, which happens when the next pod mounts the volume. Waiting for `status.capacity` before releasing the pod would therefore always time out on those drivers. So:

1. While held: done when `status.capacity` already reaches the request (full controller-side or online expansion), **or** the claim carries `FileSystemResizePending`. The bound PV is deliberately not read: PVs are cluster-scoped and would need a ClusterRole (the same reason as Decision 6), and the two claim-level signals already cover drivers with and without node-side expansion.
2. After the recreated pod is Ready: done when `status.capacity` reaches the request.

Both waits draw on the same 10-minute per-broker budget. Restarts are still unconditional (Decision 4); the conditions only decide when it is safe to release the pod and when the broker counts as resized.

The finalizer is load-bearing, not incidental. Offline filesystem expansion can only complete while the volume is unmounted, but the StatefulSet recreates a deleted pod within seconds and remounts the volume first. Holding the pod in `Terminating` with its containers stopped keeps the volume unmounted for exactly the window the resize controller needs.

**Alternative considered:** scaling the StatefulSet replicas to 0 and back. Rejected for the non-hostpath topology, where a single StatefulSet holds all N replicas — scaling it to 0 takes the whole cluster down and loses quorum, directly contradicting the availability requirement. Per-broker scaling is only expressible in the hostpath topology, which this change does not support.

Crash recovery relies on finalizer presence alone: a pod found already carrying the finalizer at the start of a reconcile was held by a previous, interrupted run, and is released once its controller-side expansion is done. Likewise, when the requested size is unchanged but a broker's claim still reports a `status.capacity` below its request (a previous run patched the claim but failed before cycling that broker), that broker is cycled; a fully resized cluster has no such broker, so an unchanged deploy stays a no-op. No additional state field is introduced.

### 6. Do not pre-check `allowVolumeExpansion`

**Chosen:** Patch the claim and let the API server reject it when the StorageClass does not permit expansion; surface that error.

Reading StorageClasses requires a ClusterRole, because they are cluster-scoped, while the operator currently holds only a namespaced Role. The API server's rejection is authoritative, already carries an accurate message, and arrives before any pod is touched — so the extra permission would buy nothing. This matches the reference implementation, which also never reads the StorageClass.

### 7. Descending ordinal order

**Chosen:** Cycle brokers from ordinal `N-1` down to `0`.

This matches both the StatefulSet controller's own rolling-update direction and the reference implementation, so the disruption order is the one operators already expect from any other RabbitMQ rollout.

### 8. Local persistent volumes are rejected, not silently skipped

**Chosen:** A changed storage size with `hostpath_configuration: true` fails the deploy immediately.

hostPath PVs have no expansion controller, so a patched claim would stay pending until the 10-minute budget expired and then report a misleading timeout. Failing immediately with an accurate message is strictly better. A silent no-op was rejected because that is precisely the current broken behaviour this change exists to remove.

### 9. Pure helpers in a separate module

**Chosen:** The quantity parser, the size classifier, the message strings and the ordinal order live in a new module `operator/src/pvc_resize.py`, which has no `kopf` or `kubernetes` imports. The cluster-facing gate, patch and pod cycle stay on `KubernetesHelper` in `handler.py`.

`handler.py` cannot be imported by a unit test: at import time it sends logging to `/proc/1/fd/1` and builds a Kubernetes client, raising when there is no in-cluster config or kubeconfig. That fails on a workstation and in the `docker build` test step, which runs `unittest discover` without cluster access. A dependency-free module is tested the same way `test_upgrade_path.py` tests `upgrade_path.py`. The cost is one more `COPY` line in `operator/Dockerfile`.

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

Documentation check: before this change, no markdown file under `docs/` mentioned `resiz`, `expansion` or `allowVolumeExpansion`, so no existing statement that PVCs cannot be resized had to be removed. The new behaviour is documented on the `rabbitmq.resources.storage` and `rabbitmq.hostpath_configuration` rows and in the hostpath upgrade note of `installation.md`.

## Open Questions

- ~~How `statusProvisioner.podReadinessTimeout` is scoped by the status provisioner image, and therefore whether its default must be raised.~~ **Resolved — no change needed.** Every status-provisioner template (`templates/status-provisioner/*.yaml`, line 1) is gated on `statusProvisioner.enabled` **and** `externalRabbitmq.enabled`. In external mode the chart deploys no RabbitMQ pods or PVCs, so the job never runs alongside a resize. For operator-managed deployments the deploy outcome is the `RabbitMQService` CR condition written by the operator itself. The other similarly named value, `global.podReadinessTimeout`, is read only by the backup daemon readiness wait (`handler.py:236`), not by the RabbitMQ pod path. `values.yaml` and `values.schema.json` are therefore unchanged.
