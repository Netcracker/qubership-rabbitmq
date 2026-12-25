## 1. Operator — storage comparison helpers

The pure logic goes into a new module `operator/src/pvc_resize.py` with no `kopf` or `kubernetes` imports, so it is unit-testable without a cluster. `handler.py` cannot be imported by tests: it logs to `/proc/1/fd/1` and builds a Kubernetes client at import time, which fails both on a workstation and in the `docker build` test step. The cluster-facing code stays on `KubernetesHelper` in `handler.py`.

- [x] 1.1 Add a helper in `operator/src/pvc_resize.py` that parses a Kubernetes quantity string (`1024Mi`, `1Gi`, `10G`) into a comparable integer number of bytes, handling both binary (`Ki/Mi/Gi/Ti`) and decimal (`K/M/G/T`) suffixes and a bare byte count
- [x] 1.2 Add a helper in `pvc_resize.py` that classifies a requested size against a current size, returning one of `unchanged` / `grow` / `shrink`
- [x] 1.3 Add the error message constants: the shrink message (`PVC shrinking is forbidden, current PVC size is <current>, desired is <desired>`), the per-broker timeout message naming the broker, and the hostpath-unsupported message
- [x] 1.4 Add a constant for the resize finalizer `netcracker.com/pvc-resize` and for the 10-minute per-volume resize budget

## 2. Operator — the validation gate

- [x] 2.1 Add a `KubernetesHelper` method that reads the current size of the RabbitMQ data PVCs, selecting them with the existing `list_rmq_pvcs` (`app=rmqlocal`) so no other component's PVC can be picked up, and returns the requested size from `self._res['storage']` alongside it
- [x] 2.2 Add a gate method that classifies the request and, for `shrink`, calls `update_status(FAILED, "Error", <shrink message>)` and raises `kopf.PermanentError` without performing any write
- [x] 2.3 In the same gate, when `is_hostpath()` is true and the classification is not `unchanged`, fail with the hostpath-unsupported message via the same `update_status` + `PermanentError` pair, performing no write
- [x] 2.4 Return early from the gate on `unchanged` so that a deploy with no size change performs no PVC read-modify-write and triggers no restart

## 3. Operator — PVC patch and per-broker cycle

- [x] 3.1 Add a method that patches each `rmqlocal` PVC's `spec.resources.requests.storage` to the requested size, following the read-mutate-replace pattern of `_ensure_pvc_annotations` (`handler.py:484-503`), and turns an `ApiException` from a StorageClass that forbids expansion into `update_status(FAILED, "Error", <cluster's claim-update message>)` + `kopf.PermanentError` (a bare `ApiException` would be retried by kopf, never reported), so the deploy fails with the cluster's own error before any pod is touched
- [x] 3.2 Add the two volume waits for one broker, sharing a single 10-minute budget and raising the per-broker timeout error on expiry: (a) while the pod is held, wait until the controller-side expansion is done — PVC `status.capacity` reached, or the PVC carries the `FileSystemResizePending` condition (the bound PV is not read: PVs are cluster-scoped and the operator has only a namespaced Role); (b) after the pod is Ready again, wait until the PVC's `status.capacity` reaches the requested size (node-side filesystem expansion completes on mount)
- [x] 3.3 Add methods to add and remove the resize finalizer on a pod, making both idempotent and retrying finalizer removal on HTTP 409 conflict
- [x] 3.4 Add a method that holds one broker down: add the finalizer, delete the pod if it has no `deletionTimestamp`, and wait until all its containers report `terminated` or `waiting` so the volume is unmounted
- [x] 3.5 Add the per-broker cycle: verify cluster health, hold the broker down, wait for the controller-side expansion (3.2a), remove the finalizer so the StatefulSet recreates the pod, wait for readiness, wait for the PVC capacity (3.2b), then verify cluster health again and abort the whole resize if it is not healthy
- [x] 3.6 Add the loop that walks ordinals from `replicas - 1` down to `0`, calling the per-broker cycle for each, and releases any pod already carrying the finalizer from a previous interrupted run once its controller-side expansion is done
- [x] 3.7 Gate the per-broker cycle on the broker's own pod being running and ready, using the existing `_pod_ready`, and fail the deploy naming the pod when it is not. No separate PVC `Bound` check is needed: an unbound claim cannot be mounted, so its pod can never be ready, and the readiness gate already covers it. Skip the gate on the recovery path (`recovering=True`), where the pod is deliberately held down and can never report ready. This also prevents a `volumeBindingMode: WaitForFirstConsumer` deadlock, where deleting the pod would remove the very consumer the claim is waiting on

## 4. Operator — wiring into the reconcile

- [x] 4.1 Call the gate at the top of the create/update reconcile, before `kub_helper.update_config()` (`handler.py:2252`), so a rejected resize mutates nothing
- [x] 4.2 Call the PVC patch and per-broker cycle after the gate and before `update_stateful_set("rmqlocal")` (`handler.py:1410`), so the template and the PVCs already agree when the StatefulSet is updated
- [x] 4.3 Confirm the resize runs inside the existing `rabbit_operation` lock so it cannot interleave with another RabbitMQ operation

## 5. Unit tests

- [x] 5.1 Create `operator/test_pvc_resize.py` using `unittest`, covering the quantity parser across binary suffixes, decimal suffixes, bare bytes, and equivalent-but-differently-written sizes (`1024Mi` vs `1Gi` must classify as `unchanged`)
- [x] 5.2 Add unit tests for the classifier covering grow, shrink and unchanged
- [x] 5.3 Add unit tests asserting the exact text of the shrink, timeout and hostpath messages, so the strings the spec requires cannot drift
- [x] 5.4 Add unit tests for the ordinal walk order, asserting descending order for a 3-replica and a 1-replica cluster
- [x] 5.5 Run `cd operator && python -m unittest test_pvc_resize.py` and confirm it passes, and run `python -m unittest test_upgrade_path.py` to confirm no regression

## 6. Helm chart

- [x] 6.1 Determine whether `statusProvisioner.podReadinessTimeout` (`values.yaml:448`, default `300`) is scoped in a way that conflicts with the 10-minute per-volume budget across N brokers — this is the open question recorded in design.md
- [x] 6.2 If it conflicts, raise the default in `values.yaml`, keep it overridable, and confirm `values.schema.json` already accepts the new value; otherwise record in design.md that no change was needed
- [x] 6.3 Run `helm lint operator/charts/helm/rabbitmq` and confirm it passes
- [x] 6.4 Run `helm template operator/charts/helm/rabbitmq` and confirm the rendered status-provisioner job carries the intended timeout and that no other manifest changed

## 7. Robot integration tests - not applicable

This feature is verified by unit tests only (section 5); no Robot suite is added. Two reasons, both structural:

- The integration-test Role (`templates/integration_tests/role.yaml`) grants `pods`, `pods/exec`, `services`, `secrets`, `statefulsets` and `deployments/scale`, but **not `persistentvolumeclaims`**. A suite therefore cannot read a claim's name, requested size or `status.capacity` - exactly the state every scenario asserts on - and cannot see the Backup Daemon claim at all.
- A grow cannot be undone. After a test grew the volumes, the next deploy with the original values is classified as a shrink and rejected, leaving the namespace un-deployable until someone edits the values by hand.

The resize is also only reachable by mutating the CR and awaiting a reconcile, so it falls outside the project rule that mandates Robot coverage for features testable *without* a redeploy. Do not re-add these tasks without first granting the test Role read access to `persistentvolumeclaims`.

## 8. Documentation

- [x] 8.1 Update the `rabbitmq.resources.storage` row in `docs/public/installation.md` (`:916`) to state that increasing the value requires a StorageClass with `allowVolumeExpansion: true`, that decreasing is not supported, and that an increase triggers a one-at-a-time broker restart
- [x] 8.2 Note in `docs/public/installation.md` that storage expansion is not supported for `rabbitmq.hostpath_configuration` deployments, near the existing hostpath guidance (`:898`, `:1384`)
- [x] 8.3 Confirm no existing documentation claims PVCs cannot be resized — a search of `docs/` for `resiz`, `expansion` and `allowVolumeExpansion` currently returns no matches in any markdown file, so there is nothing to remove; record this if it still holds

## 9. Build verification

- [x] 9.1 Run `docker build` for `operator/` and confirm the image builds with the modified `handler.py`
- [x] 9.2 Add `src/pvc_resize.py` to `operator/Dockerfile` (COPY and chmod) and copy `test_pvc_resize.py` into the build-time test step so it runs during `docker build`
