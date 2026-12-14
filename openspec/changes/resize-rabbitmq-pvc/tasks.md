## 1. Operator — storage comparison helpers

All new code goes into existing files (`operator/src/handler.py`), so no new module is added to `operator/Dockerfile`. Keep the pure logic in module-level functions so it is unit-testable without a cluster.

- [ ] 1.1 Add a module-level helper in `operator/src/handler.py` that parses a Kubernetes quantity string (`1024Mi`, `1Gi`, `10G`) into a comparable integer number of bytes, handling both binary (`Ki/Mi/Gi/Ti`) and decimal (`K/M/G/T`) suffixes and a bare byte count
- [ ] 1.2 Add a module-level helper that classifies a requested size against a current size, returning one of `unchanged` / `grow` / `shrink`
- [ ] 1.3 Add the error message constants: the shrink message (`PVC shrinking is forbidden, current PVC size is <current>, desired is <desired>`), the per-broker timeout message naming the broker, and the hostpath-unsupported message
- [ ] 1.4 Add a constant for the resize finalizer `netcracker.com/pvc-resize` and for the 10-minute per-volume resize budget

## 2. Operator — the validation gate

- [ ] 2.1 Add a `KubernetesHelper` method that reads the current size of the RabbitMQ data PVCs, selecting them with the existing `list_rmq_pvcs` (`app=rmqlocal`) so no other component's PVC can be picked up, and returns the requested size from `self._res['storage']` alongside it
- [ ] 2.2 Add a gate method that classifies the request and, for `shrink`, calls `update_status(FAILED, "Error", <shrink message>)` and raises `kopf.PermanentError` without performing any write
- [ ] 2.3 In the same gate, when `is_hostpath()` is true and the classification is not `unchanged`, fail with the hostpath-unsupported message via the same `update_status` + `PermanentError` pair, performing no write
- [ ] 2.4 Return early from the gate on `unchanged` so that a deploy with no size change performs no PVC read-modify-write and triggers no restart

## 3. Operator — PVC patch and per-broker cycle

- [ ] 3.1 Add a method that patches each `rmqlocal` PVC's `spec.resources.requests.storage` to the requested size, following the read-mutate-replace pattern of `_ensure_pvc_annotations` (`handler.py:484-503`), and lets an `ApiException` from a StorageClass that forbids expansion propagate so the deploy fails with the cluster's own claim-update error before any pod is touched
- [ ] 3.2 Add a method that waits until a single PVC's `status.capacity` reaches the requested size, bounded by the 10-minute budget, raising the per-broker timeout error on expiry
- [ ] 3.3 Add methods to add and remove the resize finalizer on a pod, making both idempotent and retrying finalizer removal on HTTP 409 conflict
- [ ] 3.4 Add a method that holds one broker down: add the finalizer, delete the pod if it has no `deletionTimestamp`, and wait until all its containers report `terminated` or `waiting` so the volume is unmounted
- [ ] 3.5 Add the per-broker cycle: verify cluster health, hold the broker down, wait for the volume capacity, remove the finalizer so the StatefulSet recreates the pod, wait for readiness, then verify cluster health again and abort the whole resize if it is not healthy
- [ ] 3.6 Add the loop that walks ordinals from `replicas - 1` down to `0`, calling the per-broker cycle for each, and releases any pod already carrying the finalizer from a previous interrupted run once its volume has reached the requested size

## 4. Operator — wiring into the reconcile

- [ ] 4.1 Call the gate at the top of the create/update reconcile, before `kub_helper.update_config()` (`handler.py:2252`), so a rejected resize mutates nothing
- [ ] 4.2 Call the PVC patch and per-broker cycle after the gate and before `update_stateful_set("rmqlocal")` (`handler.py:1410`), so the template and the PVCs already agree when the StatefulSet is updated
- [ ] 4.3 Confirm the resize runs inside the existing `rabbit_operation` lock so it cannot interleave with another RabbitMQ operation

## 5. Unit tests

- [ ] 5.1 Create `operator/test_pvc_resize.py` using `unittest`, covering the quantity parser across binary suffixes, decimal suffixes, bare bytes, and equivalent-but-differently-written sizes (`1024Mi` vs `1Gi` must classify as `unchanged`)
- [ ] 5.2 Add unit tests for the classifier covering grow, shrink and unchanged
- [ ] 5.3 Add unit tests asserting the exact text of the shrink, timeout and hostpath messages, so the strings the spec requires cannot drift
- [ ] 5.4 Add unit tests for the ordinal walk order, asserting descending order for a 3-replica and a 1-replica cluster
- [ ] 5.5 Run `cd operator && python -m unittest test_pvc_resize.py` and confirm it passes, and run `python -m unittest test_upgrade_path.py` to confirm no regression

## 6. Helm chart

- [ ] 6.1 Determine whether `statusProvisioner.podReadinessTimeout` (`values.yaml:448`, default `300`) is scoped in a way that conflicts with the 10-minute per-volume budget across N brokers — this is the open question recorded in design.md
- [ ] 6.2 If it conflicts, raise the default in `values.yaml`, keep it overridable, and confirm `values.schema.json` already accepts the new value; otherwise record in design.md that no change was needed
- [ ] 6.3 Run `helm lint operator/charts/helm/rabbitmq` and confirm it passes
- [ ] 6.4 Run `helm template operator/charts/helm/rabbitmq` and confirm the rendered status-provisioner job carries the intended timeout and that no other manifest changed

## 7. Robot integration tests

- [ ] 7.1 Add a suite under `operator/operator-robot-image/robot/tests/persistence/` for PVC resize, reusing keywords from `robot/tests/keywords.robot` and tagging it so it can be selected via `tests.tags`
- [ ] 7.2 Test: a shrink request fails the deploy with the shrink message and leaves PVC sizes and queue data unchanged
- [ ] 7.3 Test: an unchanged storage size causes no PVC modification and no pod restart
- [ ] 7.4 Test: a grow request results in every `rmqlocal` PVC reporting the new size, the same PVC names as before, queues and messages intact, and all pods Running
- [ ] 7.5 Test: during a grow, at most one RabbitMQ pod is unavailable at a time and the cluster keeps quorum
- [ ] 7.6 Test: the Backup Daemon PVC (`data-rabbitmq-backup-daemon`) is unchanged by a RabbitMQ storage resize, guarding the `app=rmqlocal` selector that scopes the feature
- [ ] 7.7 Add any Python helpers the suite needs under `robot/tests/lib/`

## 8. Documentation

- [ ] 8.1 Update the `rabbitmq.resources.storage` row in `docs/public/installation.md` (`:916`) to state that increasing the value requires a StorageClass with `allowVolumeExpansion: true`, that decreasing is not supported, and that an increase triggers a one-at-a-time broker restart
- [ ] 8.2 Note in `docs/public/installation.md` that storage expansion is not supported for `rabbitmq.hostpath_configuration` deployments, near the existing hostpath guidance (`:898`, `:1384`)
- [ ] 8.3 Confirm no existing documentation claims PVCs cannot be resized — a search of `docs/` for `resiz`, `expansion` and `allowVolumeExpansion` currently returns no matches in any markdown file, so there is nothing to remove; record this if it still holds

## 9. Build verification

- [ ] 9.1 Run `docker build` for `operator/` and confirm the image builds with the modified `handler.py`
- [ ] 9.2 Confirm no new Python file was added to `operator/src/`; if one was, add it to `operator/Dockerfile`
