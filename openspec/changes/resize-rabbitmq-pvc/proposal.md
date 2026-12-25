## Why

Increasing `rabbitmq.resources.storage` today produces silent divergence instead of a bigger disk. The operator's StatefulSet update is rejected because `volumeClaimTemplates` are immutable, which it handles by orphan-deleting and recreating the StatefulSet (`handler.py:621-630`). That recreation succeeds with the new template, but the existing PVCs are never patched: the StatefulSet claims the new size, the PVCs keep the old one, the pods keep running on the old volumes, and nothing reports an error. Only a future scale-out replica gets the requested size.

Operators therefore have no supported way to grow RabbitMQ storage, and the documentation (`installation.md:916`) says nothing about whether it is possible.

## What Changes

- The operator gains PVC resize reconciliation for the `rmqlocal` PVCs, modelled on the equivalent OpenSearch operator logic (`Netcracker/qubership-opensearch` PR #573).
- A validation gate runs at the top of the create/update reconcile, before `update_config()` mutates anything:
  - storage request equal to the current PVC size - no-op, reconcile continues normally;
  - storage request smaller than the current PVC size - deploy fails with `PVC shrinking is forbidden, current PVC size is <current>, desired is <desired>`;
  - `hostpath_configuration: true` with a changed storage size - deploy fails, because hostPath PVs have no expansion controller and the request would never complete.
- When the request is larger, each `rmqlocal` PVC is patched to the new size. A StorageClass without `allowVolumeExpansion` is not pre-checked; the API server rejects the claim update and that error fails the deploy, leaving PVCs and pods untouched.
- Each RabbitMQ pod is then cycled one at a time, highest ordinal first, to pick up the grown filesystem. A pod is held with a finalizer (`netcracker.com/pvc-resize`) while deleted so the volume stays unmounted long enough for offline filesystem expansion to complete, then released so the StatefulSet recreates it on the larger volume. Cluster health is verified before and after each pod.
- A per-pod resize that does not complete within 10 minutes fails the deploy with `timeout waiting for server <N> PVC resize`.
- All failures surface to the deploy job through the existing path: `update_status(FAILED, "Error", <message>)` followed by `kopf.PermanentError`, which the status provisioner reports against the `RabbitMQService` CR.
- Backup Daemon and any other non-`rmqlocal` PVC is out of scope and untouched; selection is by the existing `app=rmqlocal` label.
- `installation.md` documents that increasing `rabbitmq.resources.storage` requires a StorageClass with `allowVolumeExpansion: true`, and that decreasing is not supported.

Not breaking: the feature only activates when the requested storage differs from the current PVC size, so existing values files and redeploys without a size change behave exactly as before.

## Capabilities

### New Capabilities

- `rabbitmq-pvc-resize`: Operator-driven expansion of the RabbitMQ data PVCs when `rabbitmq.resources.storage` is increased, including shrink rejection, hostpath rejection, one-at-a-time pod cycling with cluster health checks, and a bounded resize timeout.

### Modified Capabilities

- *(none - `rabbitmq-upgrade-path` is unaffected; no existing requirement changes)*

## Impact

- **`operator/src/handler.py`**: new gate and resize logic on `KubernetesHelper`, called from the create/update reconcile before `update_config()` and before `update_stateful_set()`. Reuses `list_rmq_pvcs` (`:444`), `get_expected_rmq_pvc_names` (`:456`), `is_hostpath` (`:659`), `update_status` (`:1960`) and `check_cluster_state`.
- **`operator/src/pvc_resize.py`** (new): dependency-free helpers (quantity parsing, size classification, messages, ordinal order), added to `operator/Dockerfile`; unit-tested by `operator/test_pvc_resize.py`.
- **`operator/charts/helm/rabbitmq/values.yaml`** and **`values.schema.json`**: possible increase of `statusProvisioner.podReadinessTimeout` (currently `300`), which is shorter than the 10-minute resize budget. Resolved in design.
- **`docs/public/installation.md`**: the `rabbitmq.resources.storage` row (`:916`) gains the expansion requirement and the no-shrink note.
- **No Robot integration tests**: the feature is covered by unit tests only. The integration-test Role has no access to `persistentvolumeclaims`, so a suite cannot assert on claim names or sizes, and a grow cannot be reverted - it would leave the namespace un-deployable, because the next deploy with the original values is rejected as a shrink. See tasks.md section 7.
- **No RBAC changes**: `templates/role.yaml:24-40` already grants the operator `create/get/list/patch/update/watch/delete` on `pods` and `persistentvolumeclaims`. No `storageclasses` read is needed because `allowVolumeExpansion` is not pre-checked.
- **No CRD changes, no new Helm parameter, no backup daemon or image changes.**
- Out of scope: `hostpath_configuration` deployments (rejected, not supported), the Backup Daemon PVC, and retroactive resize of volumes provisioned before this change but never requested larger.
