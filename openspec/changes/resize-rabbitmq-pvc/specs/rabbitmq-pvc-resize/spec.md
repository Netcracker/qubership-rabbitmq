## Purpose

Allows the storage capacity of the RabbitMQ data volumes to be increased through a normal upgrade, growing the existing volumes in place without losing messages or definitions, and failing the deployment with a clear reason when an increase is impossible or unsafe.

## ADDED Requirements

### Requirement: Expansion of RabbitMQ data volumes

When the requested RabbitMQ storage size is larger than the size of the existing RabbitMQ data volumes, the deployment SHALL expand those volumes in place to the requested size. The same volumes SHALL be reused rather than replaced, and all RabbitMQ data on them SHALL be preserved.

#### Scenario: Upgrade with a larger storage size

- **WHEN** a deployment is performed with `rabbitmq.resources.storage` set to a value larger than the current size
- **AND** the StorageClass in use permits volume expansion
- **THEN** every RabbitMQ data volume reports the new requested size
- **AND** the volumes are the same volumes that existed before the deployment, not newly provisioned ones
- **AND** all queues, messages and definitions present before the deployment are still present afterwards
- **AND** all RabbitMQ pods are Running at the end of the deployment
- **AND** the deployment succeeds

---

### Requirement: Rejection of storage size decrease

The deployment SHALL reject a requested RabbitMQ storage size smaller than the current size of the RabbitMQ data volumes, and SHALL report the current and requested sizes in the failure message. No volume and no RabbitMQ data SHALL be modified when a decrease is rejected.

#### Scenario: Upgrade with a smaller storage size

- **WHEN** a deployment is performed with `rabbitmq.resources.storage` set to a value smaller than the current size
- **THEN** the deployment fails with a message stating that PVC shrinking is forbidden, including the current size and the requested size
- **AND** the size of every RabbitMQ data volume is unchanged
- **AND** all RabbitMQ data is unchanged

---

### Requirement: Failure when the StorageClass does not permit expansion

When the requested RabbitMQ storage size is larger than the current size but the StorageClass in use does not permit volume expansion, the deployment SHALL fail and report the error returned by the cluster for the rejected claim update. The RabbitMQ cluster SHALL remain available.

#### Scenario: Larger size on a StorageClass without expansion support

- **WHEN** a deployment is performed with a larger `rabbitmq.resources.storage`
- **AND** the StorageClass in use does not have `allowVolumeExpansion: true`
- **THEN** the deployment fails with the claim update error reported by the cluster
- **AND** the size of every RabbitMQ data volume is unchanged
- **AND** all RabbitMQ pods remain Running

---

### Requirement: No action when the storage size is unchanged

When the requested RabbitMQ storage size equals the current size of the RabbitMQ data volumes, the deployment SHALL make no change to any volume and SHALL NOT restart any RabbitMQ pod as a result of storage reconciliation.

#### Scenario: Upgrade without a storage size change

- **WHEN** a deployment is performed with `rabbitmq.resources.storage` unchanged
- **THEN** no RabbitMQ data volume is modified
- **AND** no RabbitMQ pod is restarted on account of storage reconciliation
- **AND** the deployment succeeds

---

### Requirement: Availability preserved during expansion

During an expansion the RabbitMQ brokers SHALL be restarted one at a time, in descending pod ordinal order, so that the remaining brokers stay available and quorum is never lost. The deployment SHALL verify cluster health before taking a broker down and after it returns, and SHALL NOT proceed to the next broker while the cluster is unhealthy. A broker SHALL NOT be taken down unless its own pod is running and ready, so that a broker whose volume is not mounted is never deleted in order to resize it.

#### Scenario: A broker that is not ready is never taken down

- **WHEN** an expansion reaches a broker whose pod is not running and ready
- **THEN** that broker is not taken down
- **AND** the deployment fails with a message naming that pod
- **AND** no volume is modified for that broker

#### Scenario: Brokers are cycled one at a time

- **WHEN** an expansion is in progress on a cluster with three or more replicas
- **THEN** at most one RabbitMQ pod is unavailable at any moment
- **AND** the pods are cycled from the highest ordinal down to the lowest
- **AND** quorum is maintained throughout
- **AND** all RabbitMQ pods are Running when the deployment completes

#### Scenario: Expansion stops when the cluster is unhealthy

- **WHEN** an expansion has cycled one broker
- **AND** the cluster does not return to a healthy state afterwards
- **THEN** the deployment does not take any further broker down
- **AND** the deployment fails

---

### Requirement: Bounded expansion time

The deployment SHALL wait no longer than 10 minutes for the expansion of a single RabbitMQ data volume to complete. When that limit is exceeded the deployment SHALL fail and identify the broker whose volume did not finish resizing.

#### Scenario: Expansion does not complete within the time limit

- **WHEN** an expansion is in progress
- **AND** the volume for broker `N` has not reached the requested size after 10 minutes
- **THEN** the deployment fails with a timeout message naming broker `N`

---

### Requirement: Only RabbitMQ data volumes are affected

Storage reconciliation SHALL apply only to the RabbitMQ data volumes. Volumes belonging to other components, including the Backup Daemon and any snapshot storage, SHALL NOT be modified, regardless of whether their own configured sizes change in the same deployment.

#### Scenario: Backup and snapshot sizes changed in the same deployment

- **WHEN** a deployment changes the Backup Daemon or snapshot storage size
- **THEN** the existing Backup Daemon and snapshot volumes are unchanged by RabbitMQ storage reconciliation

---

### Requirement: Expansion is not supported for local persistent volumes

When RabbitMQ is deployed on local persistent volumes rather than a StorageClass, expansion is not possible because such volumes have no expansion mechanism. The deployment SHALL reject a changed storage size in this configuration immediately, with a message stating that expansion is not supported for this storage type, rather than waiting for a resize that can never complete.

#### Scenario: Storage size changed on a local persistent volume deployment

- **WHEN** a deployment is performed with `rabbitmq.hostpath_configuration` enabled
- **AND** `rabbitmq.resources.storage` differs from the current volume size
- **THEN** the deployment fails immediately with a message that storage expansion is not supported for local persistent volumes
- **AND** no volume is modified
- **AND** all RabbitMQ pods remain Running
